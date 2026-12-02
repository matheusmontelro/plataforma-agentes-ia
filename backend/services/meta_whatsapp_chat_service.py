"""Contratos de chat para a conexao oficial do WhatsApp.

Este modulo mantem no backend a verdade da janela de atendimento e valida os
templates contra a WABA ativa antes de qualquer envio iniciado pelo navegador.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional, Sequence, Union
from urllib.parse import quote, urlsplit

from sqlalchemy import text
from sqlalchemy.orm import Session

from backend.integrations.meta_whatsapp_cloud import (
    MetaWhatsAppCloudClient,
    MetaWhatsAppCloudError,
)
from backend.models import WhatsAppCloudIntegration
from backend.services import meta_whatsapp_connection_service as connection_service
from backend.services.whatsapp_phone_identity import mobile_phone_candidates


CUSTOMER_SERVICE_WINDOW = timedelta(hours=24)
TEMPLATE_VARIABLE_PATTERN = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
TemplateParameters = Union[Sequence[str], Mapping[str, str]]
SUPPORTED_TEMPLATE_BUTTON_TYPES = {"QUICK_REPLY", "URL", "PHONE_NUMBER"}
MAX_TEMPLATE_BUTTONS = 10
MAX_TEMPLATE_URL_BUTTONS = 2
MAX_TEMPLATE_PHONE_BUTTONS = 1
MAX_TEMPLATE_BUTTON_TEXT_LENGTH = 25
MAX_TEMPLATE_BUTTON_URL_LENGTH = 2000
MAX_TEMPLATE_BUTTON_PHONE_LENGTH = 20


def normalize_whatsapp_phone(value: Any) -> str:
    phone = re.sub(r"\D", "", str(value or ""))
    if len(phone) < 7 or len(phone) > 20:
        raise connection_service.MetaWhatsAppValidationError(
            "Telefone de destino inválido"
        )
    return phone


def _utc_datetime(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        candidate = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def get_customer_service_window(
    db: Session,
    *,
    client_id: int,
    company_id: int,
    phone: str,
    now: Optional[datetime] = None,
    integration: Optional[WhatsAppCloudIntegration] = None,
) -> Dict[str, Any]:
    """Calcula a janela apenas pelo ultimo inbound do mesmo tenant/telefone."""

    normalized_phone = normalize_whatsapp_phone(phone)
    int(client_id)  # mantém validação do contrato tenant sem usar histórico legado
    current_time = _utc_datetime(now) or datetime.now(timezone.utc)
    resolved_integration = integration or require_active_meta_integration(
        db,
        company_id,
    )
    integration_company_id = getattr(resolved_integration, "company_id", None)
    if (
        integration_company_id is not None
        and int(integration_company_id) != int(company_id)
    ):
        raise connection_service.MetaWhatsAppValidationError(
            "A conexão oficial não pertence à empresa ativa"
        )
    phone_number_id = str(
        getattr(resolved_integration, "phone_number_id", None) or ""
    ).strip()
    if not phone_number_id:
        raise connection_service.MetaWhatsAppValidationError(
            "A conexão oficial não possui Phone Number ID"
        )
    phone_candidates = tuple(dict.fromkeys(mobile_phone_candidates(normalized_phone)))
    phone_placeholders = ", ".join(
        f":phone_{index}" for index in range(len(phone_candidates))
    )
    query_params = {
        "company_id": int(company_id),
        "phone_number_id": phone_number_id,
    }
    query_params.update(
        {
            f"phone_{index}": candidate
            for index, candidate in enumerate(phone_candidates)
        }
    )
    row = db.execute(
        text(
            f"""
            SELECT last_customer_message_at
              FROM meta_whatsapp_customer_windows
             WHERE company_id = :company_id
               AND phone_number_id = :phone_number_id
               AND contact_phone IN ({phone_placeholders})
             ORDER BY last_customer_message_at DESC
             LIMIT 1
            """
        ),
        query_params,
    ).fetchone()
    last_customer_message_at = _utc_datetime(
        getattr(row, "last_customer_message_at", None) if row else None
    )
    # A timestamp supplied by the provider must never create a window longer
    # than 24 hours from the server's point of view. Small clock skews are
    # therefore clamped to ``server_now`` instead of extending the deadline.
    if (
        last_customer_message_at is not None
        and last_customer_message_at > current_time
    ):
        last_customer_message_at = current_time
    expires_at = (
        last_customer_message_at + CUSTOMER_SERVICE_WINDOW
        if last_customer_message_at is not None
        else None
    )
    is_open = bool(expires_at is not None and current_time < expires_at)
    remaining_seconds = (
        max(0, int((expires_at - current_time).total_seconds()))
        if expires_at is not None
        else 0
    )
    return {
        "provider": "meta_cloud",
        "phone": normalized_phone,
        "server_now": current_time,
        "is_open": is_open,
        "last_customer_message_at": last_customer_message_at,
        "expires_at": expires_at,
        "remaining_seconds": remaining_seconds,
        "requires_template": not is_open,
    }


def active_meta_integration(
    db: Session,
    company_id: int,
) -> Optional[WhatsAppCloudIntegration]:
    return connection_service.get_active_company_whatsapp_cloud_integration(
        db,
        int(company_id),
    )


def require_active_meta_integration(
    db: Session,
    company_id: int,
) -> WhatsAppCloudIntegration:
    integration = active_meta_integration(db, company_id)
    if integration is None:
        raise connection_service.MetaWhatsAppNotConfiguredError(
            "API Oficial da Meta ativa não encontrada para esta empresa"
        )
    return integration


def ensure_freeform_window_open(
    db: Session,
    *,
    client_id: int,
    company_id: int,
    phone: str,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Bloqueia texto/midia livre somente quando o provider ativo e Meta."""

    integration = active_meta_integration(db, company_id)
    if integration is None:
        return {
            "provider": "waha",
            "phone": normalize_whatsapp_phone(phone),
            "server_now": _utc_datetime(now) or datetime.now(timezone.utc),
            "is_open": True,
            "last_customer_message_at": None,
            "expires_at": None,
            "remaining_seconds": None,
            "requires_template": False,
        }
    window = get_customer_service_window(
        db,
        client_id=client_id,
        company_id=company_id,
        phone=phone,
        now=now,
        integration=integration,
    )
    if not window["is_open"]:
        raise connection_service.MetaWhatsAppConflictError(
            "A janela de atendimento de 24 horas está fechada; envie um template aprovado"
        )
    return window


def _client_for_integration(
    integration: WhatsAppCloudIntegration,
) -> MetaWhatsAppCloudClient:
    config = connection_service.require_global_configuration()
    return MetaWhatsAppCloudClient(
        access_token=connection_service.decrypt_access_token(
            integration.access_token_encrypted
        ),
        phone_number_id=str(integration.phone_number_id),
        waba_id=str(integration.waba_id),
        app_id=config.app_id,
        app_secret=config.app_secret,
        graph_api_version=config.graph_api_version,
    )


def _component_variables(component: Mapping[str, Any]) -> list[str]:
    text_value = str(component.get("text") or "")
    variables: list[str] = []
    for match in TEMPLATE_VARIABLE_PATTERN.finditer(text_value):
        variable = match.group(1).strip()
        if variable and variable not in variables:
            variables.append(variable)
    return variables


def _contains_template_variable(value: Any) -> bool:
    if isinstance(value, str):
        return bool(TEMPLATE_VARIABLE_PATTERN.search(value))
    if isinstance(value, Mapping):
        return any(_contains_template_variable(item) for item in value.values())
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return any(_contains_template_variable(item) for item in value)
    return False


def _button_url_variable(
    button: Mapping[str, Any],
    *,
    parameter_format: str,
) -> tuple[Optional[str], Optional[str]]:
    url = str(button.get("url") or "").strip()
    if not url or len(url) > MAX_TEMPLATE_BUTTON_URL_LENGTH:
        return None, "Botão URL possui endereço inválido"
    matches = list(TEMPLATE_VARIABLE_PATTERN.finditer(url))
    residual = TEMPLATE_VARIABLE_PATTERN.sub("", url)
    if "{{" in residual or "}}" in residual:
        return None, "Botão URL possui variável inválida"
    if len(matches) > 1:
        return None, "Botão URL aceita no máximo uma variável"
    if not matches:
        return None, None
    match = matches[0]
    variable = match.group(1).strip()
    if match.end() != len(url):
        return None, "A variável do botão URL deve ficar no final"
    if parameter_format == "NAMED":
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", variable):
            return None, "Botão URL possui variável nomeada inválida"
    elif variable != "1":
        return None, "Botão URL posicional deve usar {{1}}"
    return variable, None


def _template_buttons(
    components: Sequence[Mapping[str, Any]],
) -> tuple[list[Mapping[str, Any]], Optional[str]]:
    button_components = [
        component
        for component in components
        if str(component.get("type") or "").strip().upper() == "BUTTONS"
    ]
    if not button_components:
        return [], None
    if len(button_components) != 1:
        return [], "Template com múltiplos componentes BUTTONS não é suportado"
    raw_buttons = button_components[0].get("buttons")
    if (
        isinstance(raw_buttons, (str, bytes))
        or not isinstance(raw_buttons, Sequence)
        or not raw_buttons
        or len(raw_buttons) > MAX_TEMPLATE_BUTTONS
    ):
        return [], "Componente BUTTONS possui quantidade inválida"
    if any(not isinstance(button, Mapping) for button in raw_buttons):
        return [], "Componente BUTTONS possui botão inválido"
    return list(raw_buttons), None


def _button_support(
    components: Sequence[Mapping[str, Any]],
    *,
    parameter_format: str,
) -> tuple[bool, Optional[str]]:
    buttons, shape_error = _template_buttons(components)
    if shape_error:
        return False, shape_error
    if not buttons:
        return True, None

    url_count = 0
    phone_count = 0
    families: list[str] = []
    for button in buttons:
        button_type = str(button.get("type") or "").strip().upper()
        if button_type not in SUPPORTED_TEMPLATE_BUTTON_TYPES:
            return False, f"Botão {button_type or 'desconhecido'} ainda não é suportado"
        label = str(button.get("text") or "").strip()
        if (
            not label
            or len(label) > MAX_TEMPLATE_BUTTON_TEXT_LENGTH
            or _contains_template_variable(label)
            or any(ord(character) < 32 or ord(character) == 127 for character in label)
        ):
            return False, "Texto de botão inválido"
        if button_type == "QUICK_REPLY":
            if _contains_template_variable(button):
                return False, "Botão QUICK_REPLY não aceita variável"
            families.append("QUICK_REPLY")
        elif button_type == "PHONE_NUMBER":
            phone_number = str(button.get("phone_number") or "").strip()
            if (
                not phone_number
                or len(phone_number) > MAX_TEMPLATE_BUTTON_PHONE_LENGTH
                or _contains_template_variable(button)
                or "{{" in phone_number
                or "}}" in phone_number
                or any(
                    ord(character) < 32 or ord(character) == 127
                    for character in phone_number
                )
            ):
                return False, "Botão de telefone inválido"
            phone_count += 1
            families.append("CTA")
        else:
            _, url_error = _button_url_variable(
                button,
                parameter_format=parameter_format,
            )
            if url_error:
                return False, url_error
            url_count += 1
            families.append("CTA")

    if url_count > MAX_TEMPLATE_URL_BUTTONS:
        return False, "Template possui mais de 2 botões de URL"
    if phone_count > MAX_TEMPLATE_PHONE_BUTTONS:
        return False, "Template possui mais de 1 botão de telefone"
    transitions = sum(
        left != right for left, right in zip(families, families[1:])
    )
    if transitions > 1:
        return False, "Botões de resposta rápida e de ação devem ficar em blocos contíguos"
    return True, None


def _template_support(
    *,
    category: str,
    parameter_format: str,
    components: Sequence[Mapping[str, Any]],
) -> tuple[bool, Optional[str]]:
    """Classifica templates que o payload textual atual consegue reproduzir."""

    if category == "AUTHENTICATION":
        return False, "Templates de autenticação/OTP ainda não são suportados no chat"

    dynamic_text_components = 0
    for component in components:
        component_type = str(component.get("type") or "").strip().upper()
        if component_type not in {"HEADER", "BODY", "FOOTER", "BUTTONS"}:
            return False, f"Componente {component_type or 'desconhecido'} ainda não é suportado"

        variables = _component_variables(component)
        if variables:
            if component_type not in {"HEADER", "BODY"}:
                return False, "Somente cabeçalho e corpo de texto podem ter variáveis"
            dynamic_text_components += 1

        if component_type == "HEADER":
            header_format = str(component.get("format") or "TEXT").strip().upper()
            if header_format == "AUDIO":
                return False, "A Meta não suporta AUDIO em cabeçalhos de template"
            if header_format not in {"", "TEXT", "IMAGE", "VIDEO", "DOCUMENT"}:
                return False, "Formato de cabeçalho ainda não suportado"

    if parameter_format == "POSITIONAL" and dynamic_text_components > 1:
        return False, "Template posicional com múltiplos componentes dinâmicos não é suportado"

    buttons_supported, button_reason = _button_support(
        components,
        parameter_format=parameter_format,
    )
    if not buttons_supported:
        return False, button_reason

    return True, None


def normalize_template(template: Mapping[str, Any]) -> Dict[str, Any]:
    components: list[Dict[str, Any]] = []
    for raw_component in template.get("components") or []:
        if not isinstance(raw_component, Mapping):
            continue
        component = dict(raw_component)
        if str(component.get("type") or "").strip().upper() == "HEADER":
            raw_example = component.get("example")
            if isinstance(raw_example, Mapping) and "header_handle" in raw_example:
                example = dict(raw_example)
                example.pop("header_handle", None)
                if example:
                    component["example"] = example
                else:
                    component.pop("example", None)
        components.append(component)
    variables: list[str] = []
    for component in components:
        for variable in _component_variables(component):
            if variable not in variables:
                variables.append(variable)
    parameter_format = str(
        template.get("parameter_format") or "POSITIONAL"
    ).strip().upper()
    category = str(template.get("category") or "").strip().upper()
    supported, unsupported_reason = _template_support(
        category=category,
        parameter_format=parameter_format,
        components=components,
    )
    return {
        "id": str(template.get("id") or "").strip() or None,
        "name": str(template.get("name") or "").strip(),
        "status": str(template.get("status") or "").strip().upper(),
        "category": category,
        "language": str(template.get("language") or "").strip(),
        "parameter_format": parameter_format,
        "variables": variables,
        "components": components,
        "supported": supported,
        "unsupported_reason": unsupported_reason,
        "rejected_reason": (
            str(template.get("rejected_reason") or "").strip() or None
        ),
    }


def list_approved_templates(
    db: Session,
    *,
    company_id: int,
) -> list[Dict[str, Any]]:
    integration = require_active_meta_integration(db, company_id)
    try:
        templates = _client_for_integration(integration).list_message_templates(
            status="APPROVED"
        )
    except MetaWhatsAppCloudError as exc:
        raise connection_service.MetaWhatsAppProviderError(str(exc)) from exc
    normalized = [normalize_template(template) for template in templates]
    return [
        template
        for template in normalized
        if template["name"] and template["language"]
    ]


def find_approved_template(
    db: Session,
    *,
    company_id: int,
    template_name: str,
    language_code: str,
) -> Dict[str, Any]:
    name = str(template_name or "").strip()
    language = str(language_code or "").strip()
    matches = [
        template
        for template in list_approved_templates(db, company_id=company_id)
        if template["name"] == name and template["language"] == language
    ]
    if len(matches) != 1:
        raise connection_service.MetaWhatsAppValidationError(
            "Template aprovado e idioma informados não foram encontrados nesta WABA"
        )
    template = matches[0]
    if not template.get("supported", False):
        raise connection_service.MetaWhatsAppValidationError(
            str(template.get("unsupported_reason") or "Template ainda não suportado")
        )
    return template


def template_button_metadata(template: Mapping[str, Any]) -> list[Dict[str, str]]:
    """Retorna somente a definição aprovada dos botões, sem exemplos/payloads."""

    components = [
        component
        for component in (template.get("components") or [])
        if isinstance(component, Mapping)
    ]
    buttons, _ = _template_buttons(components)
    metadata: list[Dict[str, str]] = []
    for button in buttons:
        button_type = str(button.get("type") or "").strip().upper()
        if button_type not in SUPPORTED_TEMPLATE_BUTTON_TYPES:
            continue
        entry = {
            "type": button_type,
            "text": str(button.get("text") or "").strip()[:MAX_TEMPLATE_BUTTON_TEXT_LENGTH],
        }
        if button_type == "URL":
            entry["url"] = str(button.get("url") or "").strip()[
                :MAX_TEMPLATE_BUTTON_URL_LENGTH
            ]
        elif button_type == "PHONE_NUMBER":
            entry["phone_number"] = str(
                button.get("phone_number") or ""
            ).strip()[:MAX_TEMPLATE_BUTTON_PHONE_LENGTH]
        metadata.append(entry)
    return metadata


def normalize_button_url_parameters(
    parameters: Optional[Mapping[str, str]],
) -> Dict[str, str]:
    if parameters is None:
        return {}
    if not isinstance(parameters, Mapping):
        raise connection_service.MetaWhatsAppValidationError(
            "Parâmetros de URL dos botões devem ser um objeto por índice"
        )
    normalized: Dict[str, str] = {}
    for raw_index, raw_value in parameters.items():
        index = str(raw_index).strip()
        if not re.fullmatch(r"0|[1-9][0-9]?", index) or int(index) >= MAX_TEMPLATE_BUTTONS:
            raise connection_service.MetaWhatsAppValidationError(
                "Índice de parâmetro de URL inválido"
            )
        if index in normalized:
            raise connection_service.MetaWhatsAppValidationError(
                "Índice de parâmetro de URL duplicado"
            )
        if not isinstance(raw_value, str):
            raise connection_service.MetaWhatsAppValidationError(
                "Parâmetro de URL do botão deve ser texto"
            )
        value = raw_value.strip()
        if not value or any(
            ord(character) < 32 or ord(character) == 127
            for character in value
        ):
            raise connection_service.MetaWhatsAppValidationError(
                "Parâmetro de URL do botão é inválido"
            )
        if len(quote(value, safe="")) > MAX_TEMPLATE_BUTTON_URL_LENGTH:
            raise connection_service.MetaWhatsAppValidationError(
                "Parâmetro de URL do botão excede 2000 caracteres após codificação"
            )
        normalized[index] = value
    return normalized


def _quick_reply_payload(
    template: Mapping[str, Any],
    *,
    index: int,
    label: str,
) -> str:
    identity = "\x1f".join(
        (
            str(template.get("name") or ""),
            str(template.get("language") or ""),
            str(index),
            label,
        )
    )
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    return f"whatsapp_qr_{digest}"


def build_template_components(
    template: Mapping[str, Any],
    parameters: TemplateParameters,
    *,
    button_url_parameters: Optional[Mapping[str, str]] = None,
    header_media_id: Optional[str] = None,
    header_media_type: Optional[str] = None,
    header_media_filename: Optional[str] = None,
) -> tuple[list[Dict[str, Any]], str]:
    """Monta parametros de texto e o cabecalho de midia do template aprovado."""

    parameter_format = str(
        template.get("parameter_format") or "POSITIONAL"
    ).upper()
    raw_components = [
        component
        for component in (template.get("components") or [])
        if isinstance(component, Mapping)
    ]
    buttons, button_shape_error = _template_buttons(raw_components)
    if button_shape_error:
        raise connection_service.MetaWhatsAppValidationError(button_shape_error)
    buttons_supported, button_reason = _button_support(
        raw_components,
        parameter_format=parameter_format,
    )
    if not buttons_supported:
        raise connection_service.MetaWhatsAppValidationError(
            str(button_reason or "Botões do template não suportados")
        )
    button_values = normalize_button_url_parameters(button_url_parameters)
    dynamic_components = [
        (component, _component_variables(component))
        for component in raw_components
        if _component_variables(component)
    ]

    media_headers = [
        component
        for component in raw_components
        if str(component.get("type") or "").upper() == "HEADER"
        and str(component.get("format") or "TEXT").upper()
        in {"IMAGE", "VIDEO", "DOCUMENT"}
    ]
    supplied_media_id = str(header_media_id or "").strip()
    supplied_media_type = str(header_media_type or "").strip().upper()
    supplied_media_filename = str(header_media_filename or "").strip()
    if supplied_media_type == "AUDIO":
        raise connection_service.MetaWhatsAppValidationError(
            "A Meta não suporta AUDIO em cabeçalhos de template"
        )
    if len(media_headers) > 1:
        raise connection_service.MetaWhatsAppValidationError(
            "Template com múltiplos cabeçalhos de mídia não suportado"
        )
    built: list[Dict[str, Any]] = []
    if media_headers:
        expected_type = str(media_headers[0].get("format") or "").upper()
        if not supplied_media_id or not supplied_media_type:
            raise connection_service.MetaWhatsAppValidationError(
                "Este template exige uma mídia de cabeçalho"
            )
        if supplied_media_type != expected_type:
            raise connection_service.MetaWhatsAppValidationError(
                "O tipo da mídia não corresponde ao cabeçalho do template"
            )
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,512}", supplied_media_id):
            raise connection_service.MetaWhatsAppValidationError(
                "Media ID inválido"
            )
        media_payload: Dict[str, Any] = {"id": supplied_media_id}
        if supplied_media_filename:
            if expected_type != "DOCUMENT":
                raise connection_service.MetaWhatsAppValidationError(
                    "Nome de arquivo só pode ser usado em cabeçalho DOCUMENT"
                )
            safe_filename = re.sub(
                r"[^A-Za-z0-9._-]",
                "_",
                supplied_media_filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1],
            ).strip("._")
            if not safe_filename:
                raise connection_service.MetaWhatsAppValidationError(
                    "Nome do arquivo de cabeçalho inválido"
                )
            media_payload["filename"] = safe_filename[:180]
        built.append({
            "type": "header",
            "parameters": [
                {
                    "type": expected_type.lower(),
                    expected_type.lower(): media_payload,
                }
            ],
        })
    elif supplied_media_id or supplied_media_type or supplied_media_filename:
        raise connection_service.MetaWhatsAppValidationError(
            "Este template não possui cabeçalho de mídia"
        )

    rendered_body = ""
    if parameter_format == "NAMED":
        if not isinstance(parameters, Mapping):
            raise connection_service.MetaWhatsAppValidationError(
                "Este template exige parâmetros nomeados"
            )
        supplied = {str(key): str(value) for key, value in parameters.items()}
        required = {
            variable
            for _, variables in dynamic_components
            for variable in variables
        }
        if set(supplied) != required:
            raise connection_service.MetaWhatsAppValidationError(
                "Os parâmetros nomeados não correspondem às variáveis do template"
            )
        for component, variables in dynamic_components:
            built.append({
                "type": str(component.get("type") or "body").lower(),
                "parameters": [
                    {
                        "type": "text",
                        "parameter_name": variable,
                        "text": supplied[variable],
                    }
                    for variable in variables
                ],
            })
            if str(component.get("type") or "").upper() == "BODY":
                rendered_body = str(component.get("text") or "")
                for variable in variables:
                    rendered_body = re.sub(
                        r"\{\{\s*" + re.escape(variable) + r"\s*\}\}",
                        supplied[variable],
                        rendered_body,
                    )
    else:
        if isinstance(parameters, (str, bytes)) or not isinstance(
            parameters,
            Sequence,
        ):
            raise connection_service.MetaWhatsAppValidationError(
                "Este template exige parâmetros posicionais"
            )
        if len(dynamic_components) > 1:
            raise connection_service.MetaWhatsAppValidationError(
                "Template posicional com múltiplos componentes dinâmicos não suportado"
            )
        values = [str(value) for value in parameters]
        variables = dynamic_components[0][1] if dynamic_components else []
        try:
            ordered_variables = sorted(variables, key=lambda item: int(item))
        except ValueError:
            raise connection_service.MetaWhatsAppValidationError(
                "Variáveis posicionais inválidas no template"
            ) from None
        if len(values) != len(ordered_variables):
            raise connection_service.MetaWhatsAppValidationError(
                "A quantidade de parâmetros não corresponde ao template"
            )
        if dynamic_components:
            component = dynamic_components[0][0]
            built.append({
                "type": str(component.get("type") or "body").lower(),
                "parameters": [
                    {"type": "text", "text": value}
                    for value in values
                ],
            })
            if str(component.get("type") or "").upper() == "BODY":
                rendered_body = str(component.get("text") or "")
                value_by_variable = dict(zip(ordered_variables, values))
                for variable in ordered_variables:
                    rendered_body = re.sub(
                        r"\{\{\s*" + re.escape(variable) + r"\s*\}\}",
                        value_by_variable[variable],
                        rendered_body,
                    )

    if not rendered_body:
        body_component = next(
            (
                component
                for component in raw_components
                if str(component.get("type") or "").upper() == "BODY"
            ),
            None,
        )
        rendered_body = str((body_component or {}).get("text") or "")

    required_button_value_indexes: set[str] = set()
    for index, button in enumerate(buttons):
        button_type = str(button.get("type") or "").strip().upper()
        label = str(button.get("text") or "").strip()
        if button_type == "QUICK_REPLY":
            built.append(
                {
                    "type": "button",
                    "sub_type": "quick_reply",
                    "index": str(index),
                    "parameters": [
                        {
                            "type": "payload",
                            "payload": _quick_reply_payload(
                                template,
                                index=index,
                                label=label,
                            ),
                        }
                    ],
                }
            )
            continue
        if button_type != "URL":
            continue
        variable, url_error = _button_url_variable(
            button,
            parameter_format=parameter_format,
        )
        if url_error:
            raise connection_service.MetaWhatsAppValidationError(url_error)
        url = str(button.get("url") or "").strip()
        match = next(iter(TEMPLATE_VARIABLE_PATTERN.finditer(url)), None)
        if match is None:
            continue
        parameter_index = str(index)
        required_button_value_indexes.add(parameter_index)
        if parameter_index not in button_values:
            raise connection_service.MetaWhatsAppValidationError(
                f"Informe o parâmetro da URL do botão {index + 1}"
            )
        raw_value = button_values[parameter_index]
        value = quote(raw_value, safe="")
        resolved_url = url[: match.start()] + value + url[match.end() :]
        if len(resolved_url) > MAX_TEMPLATE_BUTTON_URL_LENGTH:
            raise connection_service.MetaWhatsAppValidationError(
                "A URL final do botão excede 2000 caracteres"
            )
        try:
            parsed_url = urlsplit(resolved_url)
        except ValueError:
            parsed_url = None
        if (
            parsed_url is None
            or parsed_url.scheme.lower() != "https"
            or not parsed_url.hostname
            or parsed_url.username is not None
            or parsed_url.password is not None
        ):
            raise connection_service.MetaWhatsAppValidationError(
                "A URL final do botão é inválida"
            )
        button_parameter: Dict[str, Any] = {"type": "text", "text": value}
        if parameter_format == "NAMED" and variable:
            button_parameter["parameter_name"] = variable
        built.append(
            {
                "type": "button",
                "sub_type": "url",
                "index": parameter_index,
                "parameters": [button_parameter],
            }
        )
    if set(button_values) != required_button_value_indexes:
        raise connection_service.MetaWhatsAppValidationError(
            "Os parâmetros de URL não correspondem aos botões dinâmicos do template"
        )
    return built, rendered_body
