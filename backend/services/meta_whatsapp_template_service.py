"""Gestao segura de templates da API oficial do WhatsApp.

As regras de formato ficam neste service para que rotas HTTP e outros
consumidores montem exatamente o mesmo payload antes de chamar a Graph.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence
from urllib.parse import quote, urlsplit

from sqlalchemy.orm import Session

from backend.integrations.meta_whatsapp_cloud import MetaWhatsAppCloudError
from backend.services import meta_whatsapp_chat_service as chat_service
from backend.services import meta_whatsapp_connection_service as connection_service


TEMPLATE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,511}$")
LANGUAGE_PATTERN = re.compile(r"^[a-z]{2,3}(?:_[A-Z]{2})?$")
VARIABLE_PATTERN = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
NAMED_VARIABLE_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,79}$")
ALLOWED_CATEGORIES = {"MARKETING", "UTILITY"}
ALLOWED_PARAMETER_FORMATS = {"POSITIONAL", "NAMED"}
ALLOWED_HEADER_FORMATS = {"NONE", "TEXT", "IMAGE", "VIDEO", "DOCUMENT"}
ALLOWED_BUTTON_TYPES = {"QUICK_REPLY", "URL", "PHONE_NUMBER"}
MAX_TEMPLATE_BUTTONS = 10
MAX_URL_BUTTONS = 2
MAX_PHONE_BUTTONS = 1
MAX_BUTTON_TEXT_LENGTH = 25
MAX_BUTTON_URL_LENGTH = 2000
MAX_BUTTON_PHONE_LENGTH = 20
MAX_BUTTON_EXAMPLE_LENGTH = 1024
BUTTON_PHONE_PATTERN = re.compile(r"^\+?[0-9][0-9 ().-]*[0-9]$")
ALLOWED_TEMPLATE_STATUSES = {
    "ALL",
    "APPROVED",
    "PENDING",
    "REJECTED",
    "PAUSED",
    "DISABLED",
    "IN_APPEAL",
    "PENDING_DELETION",
    "DELETED",
}
MEDIA_RULES: Dict[str, tuple[set[str], int]] = {
    "IMAGE": ({"image/jpeg", "image/png"}, 5 * 1024 * 1024),
    "VIDEO": ({"video/mp4"}, 16 * 1024 * 1024),
    # O Nginx ativo limita o corpo a 50 MiB; 49 MiB deixa margem para o
    # envelope multipart e garante que a validacao aconteca de forma previsivel.
    "DOCUMENT": ({"application/pdf"}, 49 * 1024 * 1024),
}
MIME_EXTENSIONS: Dict[str, set[str]] = {
    "image/jpeg": {".jpg", ".jpeg"},
    "image/png": {".png"},
    "video/mp4": {".mp4"},
    "application/pdf": {".pdf"},
}
MAX_TEMPLATE_MEDIA_BYTES = max(limit for _, limit in MEDIA_RULES.values())


class MetaWhatsAppTemplateMediaTooLargeError(
    connection_service.MetaWhatsAppValidationError
):
    """A amostra excede o limite seguro do seu tipo de cabecalho."""


@dataclass(frozen=True)
class ValidatedTemplateMedia:
    media_type: str
    mimetype: str
    filename: str
    content: bytes


def _clean_non_empty(value: Any, *, label: str, max_length: int) -> str:
    if not isinstance(value, str):
        raise connection_service.MetaWhatsAppValidationError(
            f"{label} deve ser texto"
        )
    clean = value.strip()
    if not clean:
        raise connection_service.MetaWhatsAppValidationError(
            f"{label} não pode ficar vazio"
        )
    if len(clean) > max_length:
        raise connection_service.MetaWhatsAppValidationError(
            f"{label} excede {max_length} caracteres"
        )
    return clean


def _variables(text_value: str, *, parameter_format: str) -> list[str]:
    matches = [match.group(1).strip() for match in VARIABLE_PATTERN.finditer(text_value)]
    residual = VARIABLE_PATTERN.sub("", text_value)
    if "{{" in residual or "}}" in residual:
        raise connection_service.MetaWhatsAppValidationError(
            "Há uma variável com chaves inválidas no template"
        )
    if any(not item for item in matches):
        raise connection_service.MetaWhatsAppValidationError(
            "Há uma variável vazia no template"
        )

    unique: list[str] = []
    for item in matches:
        if item not in unique:
            unique.append(item)
    if parameter_format == "NAMED":
        if any(not NAMED_VARIABLE_PATTERN.fullmatch(item) for item in unique):
            raise connection_service.MetaWhatsAppValidationError(
                "Variáveis nomeadas devem usar apenas letras minúsculas, números e underscore"
            )
    else:
        if any(not item.isdigit() or item.startswith("0") for item in unique):
            raise connection_service.MetaWhatsAppValidationError(
                "Variáveis posicionais devem usar números como {{1}}, {{2}}"
            )
        ordered = sorted({int(item) for item in unique})
        if ordered != list(range(1, len(ordered) + 1)):
            raise connection_service.MetaWhatsAppValidationError(
                "Variáveis posicionais devem ser contínuas a partir de {{1}}"
            )
        unique = [str(item) for item in ordered]
    return unique


def _validated_examples(
    examples: Any,
    variables: Sequence[str],
    *,
    parameter_format: str,
    label: str,
) -> list[str] | Dict[str, str]:
    if parameter_format == "NAMED":
        if not isinstance(examples, Mapping):
            raise connection_service.MetaWhatsAppValidationError(
                f"{label} exige exemplos nomeados"
            )
        if any(not isinstance(key, str) or not isinstance(value, str) for key, value in examples.items()):
            raise connection_service.MetaWhatsAppValidationError(
                f"{label} possui exemplo inválido"
            )
        normalized = {str(key): str(value).strip() for key, value in examples.items()}
        if set(normalized) != set(variables):
            raise connection_service.MetaWhatsAppValidationError(
                f"Os exemplos de {label.lower()} devem corresponder exatamente às variáveis"
            )
        if any(not value or len(value) > 1024 for value in normalized.values()):
            raise connection_service.MetaWhatsAppValidationError(
                f"{label} possui exemplo vazio ou muito longo"
            )
        return normalized

    if isinstance(examples, (str, bytes)) or not isinstance(examples, Sequence):
        raise connection_service.MetaWhatsAppValidationError(
            f"{label} exige uma lista de exemplos posicionais"
        )
    if any(not isinstance(value, str) for value in examples):
        raise connection_service.MetaWhatsAppValidationError(
            f"{label} possui exemplo inválido"
        )
    normalized_list = [str(value).strip() for value in examples]
    if len(normalized_list) != len(variables):
        raise connection_service.MetaWhatsAppValidationError(
            f"A quantidade de exemplos de {label.lower()} não corresponde às variáveis"
        )
    if any(not value or len(value) > 1024 for value in normalized_list):
        raise connection_service.MetaWhatsAppValidationError(
            f"{label} possui exemplo vazio ou muito longo"
        )
    return normalized_list


def _text_component(
    component_type: str,
    raw_component: Mapping[str, Any],
    *,
    parameter_format: str,
    max_length: int,
) -> tuple[Dict[str, Any], list[str]]:
    text_value = _clean_non_empty(
        raw_component.get("text"),
        label=("Cabeçalho" if component_type == "HEADER" else "Corpo"),
        max_length=max_length,
    )
    variables = _variables(text_value, parameter_format=parameter_format)
    raw_examples = raw_component.get("examples")
    if variables:
        examples = _validated_examples(
            raw_examples,
            variables,
            parameter_format=parameter_format,
            label=("Cabeçalho" if component_type == "HEADER" else "Corpo"),
        )
    else:
        if raw_examples not in (None, [], {}):
            raise connection_service.MetaWhatsAppValidationError(
                "Exemplos só podem ser informados quando o texto possui variáveis"
            )
        examples = [] if parameter_format == "POSITIONAL" else {}

    component: Dict[str, Any] = {"type": component_type, "text": text_value}
    if component_type == "HEADER":
        component["format"] = "TEXT"
    if variables:
        if parameter_format == "NAMED":
            component["example"] = {
                (
                    "header_text_named_params"
                    if component_type == "HEADER"
                    else "body_text_named_params"
                ): [
                    {"param_name": variable, "example": examples[variable]}
                    for variable in variables
                ]
            }
        elif component_type == "HEADER":
            component["example"] = {"header_text": list(examples)}
        else:
            component["example"] = {"body_text": [list(examples)]}
    return component, variables


def _optional_value_present(value: Any) -> bool:
    return value not in (None, "", [], {})


def _has_control_or_whitespace(value: str) -> bool:
    return any(
        character.isspace() or ord(character) < 32 or ord(character) == 127
        for character in value
    )


def _validate_https_url(value: str, *, label: str) -> None:
    if _has_control_or_whitespace(value):
        raise connection_service.MetaWhatsAppValidationError(
            f"{label} não pode conter espaços ou caracteres de controle"
        )
    try:
        parsed = urlsplit(value)
        parsed_port = parsed.port
    except ValueError:
        raise connection_service.MetaWhatsAppValidationError(
            f"{label} é inválida"
        ) from None
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed_port is not None and not (1 <= parsed_port <= 65535)
    ):
        raise connection_service.MetaWhatsAppValidationError(
            f"{label} deve ser uma URL HTTPS válida e sem credenciais"
        )


def _button_url(
    raw_button: Mapping[str, Any],
    *,
    parameter_format: str,
) -> Dict[str, Any]:
    url = _clean_non_empty(
        raw_button.get("url"),
        label="URL do botão",
        max_length=MAX_BUTTON_URL_LENGTH,
    )
    raw_matches = list(VARIABLE_PATTERN.finditer(url))
    variables = _variables(url, parameter_format=parameter_format)
    if len(raw_matches) > 1 or len(variables) > 1:
        raise connection_service.MetaWhatsAppValidationError(
            "A URL do botão aceita no máximo uma variável"
        )
    if raw_matches and raw_matches[0].end() != len(url):
        raise connection_service.MetaWhatsAppValidationError(
            "A variável da URL deve ficar no final"
        )

    example: Optional[str] = None
    raw_example = raw_button.get("example")
    if raw_matches:
        if (
            isinstance(raw_example, (str, bytes))
            or not isinstance(raw_example, Sequence)
            or len(raw_example) != 1
            or not isinstance(raw_example[0], str)
        ):
            raise connection_service.MetaWhatsAppValidationError(
                "A URL dinâmica exige exatamente um exemplo"
            )
        example = raw_example[0].strip()
        if (
            not example
            or len(example) > MAX_BUTTON_EXAMPLE_LENGTH
            or any(ord(character) < 32 or ord(character) == 127 for character in example)
        ):
            raise connection_service.MetaWhatsAppValidationError(
                "O exemplo da URL dinâmica é inválido"
            )
        resolved_url = (
            url[: raw_matches[0].start()]
            + quote(example, safe="")
            + url[raw_matches[0].end() :]
        )
        if len(resolved_url) > MAX_BUTTON_URL_LENGTH:
            raise connection_service.MetaWhatsAppValidationError(
                "A URL final do botão excede 2000 caracteres"
            )
        _validate_https_url(resolved_url, label="URL do botão")

        prefix = url[: raw_matches[0].start()]
        try:
            parsed_prefix = urlsplit(prefix)
        except ValueError:
            parsed_prefix = None
        if (
            parsed_prefix is None
            or not parsed_prefix.hostname
            or not any(
                marker
                in prefix[
                    len(f"{parsed_prefix.scheme}://{parsed_prefix.netloc}") :
                ]
                for marker in ("/", "?", "#")
            )
        ):
            raise connection_service.MetaWhatsAppValidationError(
                "A variável deve ser apenas o sufixo do caminho, consulta ou fragmento da URL"
            )
    else:
        if _optional_value_present(raw_example):
            raise connection_service.MetaWhatsAppValidationError(
                "URL estática não aceita exemplo"
            )
        _validate_https_url(url, label="URL do botão")

    button: Dict[str, Any] = {
        "type": "URL",
        "text": _clean_non_empty(
            raw_button.get("text"),
            label="Texto do botão",
            max_length=MAX_BUTTON_TEXT_LENGTH,
        ),
        "url": url,
    }
    if example is not None:
        button["example"] = [example]
    return button


def _button_component(
    raw_buttons: Any,
    *,
    parameter_format: str,
) -> Optional[Dict[str, Any]]:
    if raw_buttons in (None, []):
        return None
    if isinstance(raw_buttons, (str, bytes)) or not isinstance(raw_buttons, Sequence):
        raise connection_service.MetaWhatsAppValidationError(
            "Botões devem ser informados em uma lista"
        )
    if not raw_buttons or len(raw_buttons) > MAX_TEMPLATE_BUTTONS:
        raise connection_service.MetaWhatsAppValidationError(
            "O template aceita de 1 a 10 botões"
        )

    buttons: list[Dict[str, Any]] = []
    families: list[str] = []
    url_count = 0
    phone_count = 0
    for raw_button in raw_buttons:
        if not isinstance(raw_button, Mapping):
            raise connection_service.MetaWhatsAppValidationError(
                "Botão inválido"
            )
        raw_type = raw_button.get("type")
        if not isinstance(raw_type, str):
            raise connection_service.MetaWhatsAppValidationError(
                "Tipo do botão deve ser texto"
            )
        button_type = raw_type.strip().upper()
        if button_type not in ALLOWED_BUTTON_TYPES:
            raise connection_service.MetaWhatsAppValidationError(
                "Botão deve ser QUICK_REPLY, URL ou PHONE_NUMBER"
            )
        text_value = _clean_non_empty(
            raw_button.get("text"),
            label="Texto do botão",
            max_length=MAX_BUTTON_TEXT_LENGTH,
        )
        if (
            VARIABLE_PATTERN.search(text_value)
            or "{{" in text_value
            or "}}" in text_value
            or any(ord(character) < 32 or ord(character) == 127 for character in text_value)
        ):
            raise connection_service.MetaWhatsAppValidationError(
                "Texto do botão não aceita variáveis ou caracteres de controle"
            )
        if button_type == "QUICK_REPLY":
            if any(
                _optional_value_present(raw_button.get(field))
                for field in ("url", "phone_number", "example")
            ):
                raise connection_service.MetaWhatsAppValidationError(
                    "QUICK_REPLY aceita apenas o texto do botão"
                )
            button = {"type": button_type, "text": text_value}
            families.append("QUICK_REPLY")
        elif button_type == "PHONE_NUMBER":
            if _optional_value_present(raw_button.get("url")) or _optional_value_present(
                raw_button.get("example")
            ):
                raise connection_service.MetaWhatsAppValidationError(
                    "PHONE_NUMBER aceita apenas texto e telefone"
                )
            phone_number = _clean_non_empty(
                raw_button.get("phone_number"),
                label="Telefone do botão",
                max_length=MAX_BUTTON_PHONE_LENGTH,
            )
            phone_digits = re.sub(r"\D", "", phone_number)
            if (
                not BUTTON_PHONE_PATTERN.fullmatch(phone_number)
                or len(phone_digits) < 7
                or len(phone_digits) > 15
                or phone_digits.startswith("0")
            ):
                raise connection_service.MetaWhatsAppValidationError(
                    "Telefone do botão deve estar em formato internacional"
                )
            phone_count += 1
            button = {
                "type": button_type,
                "text": text_value,
                "phone_number": phone_digits,
            }
            families.append("CTA")
        else:
            if _optional_value_present(raw_button.get("phone_number")):
                raise connection_service.MetaWhatsAppValidationError(
                    "Botão URL não aceita telefone"
                )
            url_count += 1
            button = _button_url(
                {**raw_button, "text": text_value},
                parameter_format=parameter_format,
            )
            families.append("CTA")
        buttons.append(button)

    if url_count > MAX_URL_BUTTONS:
        raise connection_service.MetaWhatsAppValidationError(
            "O template aceita no máximo 2 botões de URL"
        )
    if phone_count > MAX_PHONE_BUTTONS:
        raise connection_service.MetaWhatsAppValidationError(
            "O template aceita no máximo 1 botão de telefone"
        )
    family_transitions = sum(
        left != right for left, right in zip(families, families[1:])
    )
    if family_transitions > 1:
        raise connection_service.MetaWhatsAppValidationError(
            "Botões de resposta rápida e de ação devem ficar em blocos contíguos"
        )
    return {"type": "BUTTONS", "buttons": buttons}


def build_create_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not TEMPLATE_NAME_PATTERN.fullmatch(name):
        raise connection_service.MetaWhatsAppValidationError(
            "O nome deve começar com letra minúscula e usar apenas letras minúsculas, números e underscore"
        )
    category = str(payload.get("category") or "").strip().upper()
    if category not in ALLOWED_CATEGORIES:
        raise connection_service.MetaWhatsAppValidationError(
            "A categoria deve ser MARKETING ou UTILITY"
        )
    language = str(payload.get("language") or "").strip()
    if not LANGUAGE_PATTERN.fullmatch(language):
        raise connection_service.MetaWhatsAppValidationError(
            "Código de idioma inválido; use por exemplo pt_BR"
        )
    parameter_format = str(payload.get("parameter_format") or "").strip().upper()
    if parameter_format not in ALLOWED_PARAMETER_FORMATS:
        raise connection_service.MetaWhatsAppValidationError(
            "O formato de parâmetros deve ser POSITIONAL ou NAMED"
        )

    raw_body = payload.get("body")
    if not isinstance(raw_body, Mapping):
        raise connection_service.MetaWhatsAppValidationError(
            "O corpo do template é obrigatório"
        )
    body, body_variables = _text_component(
        "BODY",
        raw_body,
        parameter_format=parameter_format,
        max_length=1024,
    )

    components: list[Dict[str, Any]] = []
    header_variables: list[str] = []
    raw_header = payload.get("header")
    if raw_header is not None:
        if not isinstance(raw_header, Mapping):
            raise connection_service.MetaWhatsAppValidationError(
                "Cabeçalho inválido"
            )
        header_format = str(raw_header.get("format") or "NONE").strip().upper()
        if header_format not in ALLOWED_HEADER_FORMATS:
            if header_format == "AUDIO":
                raise connection_service.MetaWhatsAppValidationError(
                    "A Meta não suporta AUDIO em cabeçalhos de template"
                )
            raise connection_service.MetaWhatsAppValidationError(
                "Cabeçalho deve ser NONE, TEXT, IMAGE, VIDEO ou DOCUMENT"
            )
        if header_format == "NONE":
            if any(raw_header.get(key) not in (None, "", [], {}) for key in ("text", "examples", "media_handle")):
                raise connection_service.MetaWhatsAppValidationError(
                    "Cabeçalho NONE não aceita conteúdo"
                )
        elif header_format == "TEXT":
            if raw_header.get("media_handle") not in (None, ""):
                raise connection_service.MetaWhatsAppValidationError(
                    "Cabeçalho TEXT não aceita media_handle"
                )
            header, header_variables = _text_component(
                "HEADER",
                raw_header,
                parameter_format=parameter_format,
                max_length=60,
            )
            components.append(header)
        else:
            if raw_header.get("text") not in (None, "") or raw_header.get("examples") not in (None, [], {}):
                raise connection_service.MetaWhatsAppValidationError(
                    "Cabeçalho de mídia não aceita texto ou exemplos de texto"
                )
            raw_media_handle = raw_header.get("media_handle")
            media_handle = (
                raw_media_handle if isinstance(raw_media_handle, str) else ""
            )
            if (
                not media_handle.strip()
                or len(media_handle) > 4096
                or any(
                    ord(character) < 32 or ord(character) == 127
                    for character in media_handle
                )
            ):
                raise connection_service.MetaWhatsAppValidationError(
                    "Identificador da amostra de mídia inválido"
                )
            components.append(
                {
                    "type": "HEADER",
                    "format": header_format,
                    "example": {"header_handle": [media_handle]},
                }
            )

    if (
        parameter_format == "POSITIONAL"
        and header_variables
        and body_variables
    ):
        raise connection_service.MetaWhatsAppValidationError(
            "Templates posicionais com variáveis no cabeçalho e no corpo não são suportados no chat"
        )
    components.append(body)

    raw_footer = payload.get("footer")
    if raw_footer not in (None, ""):
        footer = _clean_non_empty(raw_footer, label="Rodapé", max_length=60)
        if VARIABLE_PATTERN.search(footer) or "{{" in footer or "}}" in footer:
            raise connection_service.MetaWhatsAppValidationError(
                "Rodapé não aceita variáveis"
            )
        components.append({"type": "FOOTER", "text": footer})

    buttons = _button_component(
        payload.get("buttons"),
        parameter_format=parameter_format,
    )
    if buttons is not None:
        components.append(buttons)

    return {
        "name": name,
        "category": category,
        "language": language,
        "parameter_format": parameter_format,
        "components": components,
    }


def list_templates(
    db: Session,
    *,
    company_id: int,
    status: str = "APPROVED",
) -> list[Dict[str, Any]]:
    requested_status = str(status or "APPROVED").strip().upper()
    if requested_status not in ALLOWED_TEMPLATE_STATUSES:
        raise connection_service.MetaWhatsAppValidationError(
            "Status de template inválido"
        )
    integration = chat_service.require_active_meta_integration(db, company_id)
    try:
        templates = chat_service._client_for_integration(
            integration
        ).list_message_templates(
            status=None if requested_status == "ALL" else requested_status
        )
    except MetaWhatsAppCloudError as exc:
        raise connection_service.MetaWhatsAppProviderError(str(exc)) from exc
    return [
        normalized
        for normalized in (chat_service.normalize_template(item) for item in templates)
        if normalized["name"] and normalized["language"]
    ]


def create_template(
    db: Session,
    *,
    company_id: int,
    payload: Mapping[str, Any],
) -> Dict[str, Any]:
    graph_payload = build_create_payload(payload)
    integration = chat_service.require_active_meta_integration(db, company_id)
    try:
        response = chat_service._client_for_integration(
            integration
        ).create_message_template(graph_payload)
    except MetaWhatsAppCloudError as exc:
        raise connection_service.MetaWhatsAppProviderError(str(exc)) from exc
    merged: Dict[str, Any] = dict(graph_payload)
    merged.update(response)
    merged.setdefault("status", "PENDING")
    return chat_service.normalize_template(merged)


def _clean_mimetype(value: Any) -> str:
    return str(value or "").split(";", 1)[0].strip().lower()


def media_size_limit(mimetype: str) -> int:
    clean_mimetype = _clean_mimetype(mimetype)
    for _, (allowed_mimetypes, size_limit) in MEDIA_RULES.items():
        if clean_mimetype in allowed_mimetypes:
            return size_limit
    if clean_mimetype.startswith("audio/"):
        raise connection_service.MetaWhatsAppValidationError(
            "A Meta não suporta AUDIO em cabeçalhos de template"
        )
    raise connection_service.MetaWhatsAppValidationError(
        "Mídia inválida; use JPG/PNG, MP4 ou PDF"
    )


def _matches_signature(content: bytes, mimetype: str) -> bool:
    if mimetype == "image/jpeg":
        return content.startswith(b"\xff\xd8\xff")
    if mimetype == "image/png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if mimetype == "video/mp4":
        return len(content) >= 12 and content[4:8] == b"ftyp"
    if mimetype == "application/pdf":
        return content.startswith(b"%PDF-")
    return False


def validate_media(
    content: bytes,
    *,
    mimetype: str,
    filename: str,
    expected_type: Optional[str] = None,
) -> ValidatedTemplateMedia:
    clean_mimetype = _clean_mimetype(mimetype)
    media_type = next(
        (
            candidate
            for candidate, (allowed_mimetypes, _) in MEDIA_RULES.items()
            if clean_mimetype in allowed_mimetypes
        ),
        "",
    )
    if not media_type:
        if clean_mimetype.startswith("audio/"):
            raise connection_service.MetaWhatsAppValidationError(
                "A Meta não suporta AUDIO em cabeçalhos de template"
            )
        raise connection_service.MetaWhatsAppValidationError(
            "Mídia inválida; use JPG/PNG, MP4 ou PDF"
        )
    requested_type = str(expected_type or media_type).strip().upper()
    if requested_type == "AUDIO":
        raise connection_service.MetaWhatsAppValidationError(
            "A Meta não suporta AUDIO em cabeçalhos de template"
        )
    if requested_type != media_type:
        raise connection_service.MetaWhatsAppValidationError(
            "O tipo informado não corresponde ao MIME do arquivo"
        )
    if not content:
        raise connection_service.MetaWhatsAppValidationError(
            "O arquivo de mídia está vazio"
        )
    _, size_limit = MEDIA_RULES[media_type]
    if len(content) > size_limit:
        raise MetaWhatsAppTemplateMediaTooLargeError(
            f"O arquivo excede o limite de {size_limit // (1024 * 1024)} MB para {media_type}"
        )
    if not _matches_signature(content, clean_mimetype):
        raise connection_service.MetaWhatsAppValidationError(
            "O conteúdo do arquivo não corresponde ao MIME informado"
        )
    clean_filename = str(filename or "media").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    clean_filename = re.sub(r"[^A-Za-z0-9._-]", "_", clean_filename).strip("._") or "media"
    extension = (
        f".{clean_filename.rsplit('.', 1)[-1].lower()}"
        if "." in clean_filename
        else ""
    )
    if extension not in MIME_EXTENSIONS[clean_mimetype]:
        raise connection_service.MetaWhatsAppValidationError(
            "A extensão do arquivo não corresponde ao MIME informado"
        )
    return ValidatedTemplateMedia(
        media_type=media_type,
        mimetype=clean_mimetype,
        filename=clean_filename[:180],
        content=bytes(content),
    )


def upload_template_sample(
    db: Session,
    *,
    company_id: int,
    content: bytes,
    mimetype: str,
    filename: str,
) -> tuple[str, ValidatedTemplateMedia]:
    media = validate_media(content, mimetype=mimetype, filename=filename)
    integration = chat_service.require_active_meta_integration(db, company_id)
    try:
        handle = chat_service._client_for_integration(
            integration
        ).upload_template_sample(
            media.content,
            media.mimetype,
            media.filename,
        )
    except MetaWhatsAppCloudError as exc:
        raise connection_service.MetaWhatsAppProviderError(str(exc)) from exc
    return handle, media


def _template_media_filename(media_id: str, extension: str) -> str:
    # Provider IDs are references, never public URLs or filesystem paths.
    digest = hashlib.sha256(str(media_id).encode("utf-8")).hexdigest()
    return f"template-{digest}{extension}"


def stored_template_header_media(
    *, company_id: int, media_id: str | None, media_type: str | None,
) -> Dict[str, Any]:
    """Find only the exact upload saved by this company; legacy IDs have no preview."""
    from backend.services.meta_whatsapp_media_storage import (
        build_meta_whatsapp_media_url, resolve_meta_whatsapp_media_path,
    )

    if not media_id or not media_type:
        return {}
    allowed, _ = MEDIA_RULES.get(str(media_type).upper(), (set(), 0))
    for mimetype in sorted(allowed):
        for extension in sorted(MIME_EXTENSIONS[mimetype]):
            filename = _template_media_filename(media_id, extension)
            path = resolve_meta_whatsapp_media_path(company_id, filename)
            if path.is_file():
                return {
                    "headerMediaUrl": build_meta_whatsapp_media_url(company_id, filename),
                    "headerMediaMimeType": mimetype,
                    "headerMediaFileSize": path.stat().st_size,
                }
    return {}


def upload_template_send_media(
    db: Session,
    *,
    company_id: int,
    template_name: str,
    language_code: str,
    expected_type: str,
    content: bytes,
    mimetype: str,
    filename: str,
) -> tuple[str, ValidatedTemplateMedia]:
    template = chat_service.find_approved_template(
        db,
        company_id=company_id,
        template_name=template_name,
        language_code=language_code,
    )
    header = next(
        (
            component
            for component in template.get("components", [])
            if str(component.get("type") or "").upper() == "HEADER"
        ),
        None,
    )
    header_format = str((header or {}).get("format") or "").upper()
    requested_type = str(expected_type or "").strip().upper()
    if requested_type == "AUDIO":
        raise connection_service.MetaWhatsAppValidationError(
            "A Meta não suporta AUDIO em cabeçalhos de template"
        )
    if header_format not in MEDIA_RULES or requested_type != header_format:
        raise connection_service.MetaWhatsAppValidationError(
            "O tipo da mídia não corresponde ao cabeçalho do template aprovado"
        )
    media = validate_media(
        content,
        mimetype=mimetype,
        filename=filename,
        expected_type=requested_type,
    )
    integration = chat_service.require_active_meta_integration(db, company_id)
    try:
        media_id = chat_service._client_for_integration(integration).upload_media(
            media.content,
            media.mimetype,
            media.filename,
        )
    except MetaWhatsAppCloudError as exc:
        raise connection_service.MetaWhatsAppProviderError(str(exc)) from exc
    from backend.services.meta_whatsapp_media_storage import store_meta_whatsapp_media

    extension = sorted(MIME_EXTENSIONS[media.mimetype])[0]
    store_meta_whatsapp_media(
        company_id, _template_media_filename(media_id, extension), media.content,
    )
    return media_id, media
