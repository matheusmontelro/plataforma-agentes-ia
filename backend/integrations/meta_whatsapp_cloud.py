"""Cliente estrito para a API oficial do WhatsApp Cloud da Meta.

Este modulo concentra as chamadas Graph usadas tanto pelo onboarding quanto pelo
runtime. Credenciais nunca sao adicionadas a URLs, logs ou mensagens de erro.
"""

from __future__ import annotations

import mimetypes
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Mapping, Optional
from urllib.parse import unquote, urlparse

import requests

from backend.services.meta_whatsapp_media_storage import (
    build_meta_whatsapp_media_url,
    store_meta_whatsapp_media,
)


DEFAULT_GRAPH_API_VERSION = "v25.0"
DEFAULT_CONNECT_TIMEOUT_SECONDS = 5
DEFAULT_READ_TIMEOUT_SECONDS = 30
DEFAULT_MEDIA_READ_TIMEOUT_SECONDS = 60
PROFILE_CONNECT_TIMEOUT_SECONDS = 3
PROFILE_READ_TIMEOUT_SECONDS = 5
MAX_PROFILE_PICTURE_URL_LENGTH = 2048
MAX_TEMPLATE_PAGES = 20
MAX_TEMPLATES_PER_PAGE = 100
MAX_TEMPLATE_UPLOAD_FILENAME_LENGTH = 180
MAX_MEDIA_DOWNLOAD_BYTES = int(
    os.getenv("META_WHATSAPP_MAX_MEDIA_BYTES", str(64 * 1024 * 1024))
)


class MetaWhatsAppCloudError(RuntimeError):
    """Erro sanitizado de comunicacao com a Graph API."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        graph_code: Optional[int] = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.graph_code = graph_code
        self.retryable = retryable


@dataclass(frozen=True)
class MetaMediaDownload:
    content: bytes
    mimetype: str
    filename: str


def _clean_graph_version(value: Optional[str]) -> str:
    version = str(value or DEFAULT_GRAPH_API_VERSION).strip()
    if not re.fullmatch(r"v\d+(?:\.\d+)?", version):
        raise ValueError("Versao da Graph API invalida")
    return version


def _digits_only(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _safe_filename(value: Any, *, mimetype: str = "") -> str:
    basename = Path(str(value or "media")).name
    sanitized = re.sub(r"[^A-Za-z0-9._-]", "_", basename).strip("._") or "media"
    if "." not in sanitized:
        guessed = mimetypes.guess_extension((mimetype or "").split(";", 1)[0].strip())
        if guessed:
            sanitized = f"{sanitized}{guessed}"
    return sanitized[:180]


def _is_ogg_opus_voice(content: bytes, mimetype: str) -> bool:
    clean_mimetype = str(mimetype or "").split(";", 1)[0].strip().lower()
    header = bytes(content[:512])
    return (
        clean_mimetype == "audio/ogg"
        and header.startswith(b"OggS")
        and b"OpusHead" in header
    )


def _safe_whatsapp_profile_picture_url(
    value: Any,
    *,
    sensitive_values: Iterable[str] = (),
) -> Optional[str]:
    """Aceita somente a URL HTTPS temporária servida pelo WhatsApp."""

    candidate = str(value or "").strip()
    if (
        not candidate
        or len(candidate) > MAX_PROFILE_PICTURE_URL_LENGTH
        or any(
            character == "\\" or character.isspace()
            for character in candidate
        )
    ):
        return None
    try:
        parsed = urlparse(candidate)
        port = parsed.port
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme.lower() != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, 443)
        or not (
            hostname == "whatsapp.net"
            or hostname.endswith(".whatsapp.net")
        )
    ):
        return None

    decoded_candidates = {candidate}
    decoded_candidate = candidate
    for _ in range(2):
        decoded_candidate = unquote(decoded_candidate)
        decoded_candidates.add(decoded_candidate)
    for secret in sensitive_values:
        clean_secret = str(secret or "")
        if clean_secret and any(
            clean_secret in decoded for decoded in decoded_candidates
        ):
            return None
    return candidate


class MetaWhatsAppCloudClient:
    """Wrapper sincrono, testavel e sem estado global para a Graph API."""

    def __init__(
        self,
        access_token: Optional[str] = None,
        phone_number_id: Optional[str] = None,
        waba_id: Optional[str] = None,
        app_id: Optional[str] = None,
        app_secret: Optional[str] = None,
        graph_api_version: Optional[str] = None,
        callback_url: Optional[str] = None,
        session: Optional[requests.Session] = None,
        connect_timeout_seconds: int = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        read_timeout_seconds: int = DEFAULT_READ_TIMEOUT_SECONDS,
    ) -> None:
        self.access_token = str(access_token or "").strip()
        self.phone_number_id = str(phone_number_id or "").strip()
        self.waba_id = str(waba_id or "").strip()
        self.app_id = str(app_id or os.getenv("META_WHATSAPP_APP_ID", "")).strip()
        self.app_secret = str(app_secret or os.getenv("META_WHATSAPP_APP_SECRET", "")).strip()
        self.graph_api_version = _clean_graph_version(
            graph_api_version
            or os.getenv("META_WHATSAPP_GRAPH_API_VERSION")
        )
        self.callback_url = str(callback_url or "").strip()
        self.session = session or requests.Session()
        self.timeout = (int(connect_timeout_seconds), int(read_timeout_seconds))

    @property
    def base_url(self) -> str:
        return f"https://graph.facebook.com/{self.graph_api_version}"

    def _token(self, override: Optional[str] = None) -> str:
        token = str(override or self.access_token or "").strip()
        if not token:
            raise MetaWhatsAppCloudError("Token da API oficial nao configurado")
        return token

    def _phone_id(self, override: Optional[str] = None) -> str:
        phone_number_id = str(override or self.phone_number_id or "").strip()
        if not phone_number_id:
            raise MetaWhatsAppCloudError("Phone Number ID nao configurado")
        return phone_number_id

    def _waba(self, override: Optional[str] = None) -> str:
        waba_id = str(override or self.waba_id or "").strip()
        if not waba_id:
            raise MetaWhatsAppCloudError("WABA ID nao configurado")
        return waba_id

    def _sanitize_error_text(
        self,
        value: Any,
        *,
        extra_secrets: Iterable[str] = (),
    ) -> str:
        text = str(value or "Falha na API oficial do WhatsApp").strip()
        secrets = (self.access_token, self.app_secret, *extra_secrets)
        for secret in secrets:
            if secret:
                text = text.replace(secret, "[REDACTED]")
        text = re.sub(
            r"(?i)(access_token|client_secret|authorization)(\s*[:=]\s*)[^\s&,]+",
            r"\1\2[REDACTED]",
            text,
        )
        return text[:500]

    def _raise_for_graph_error(
        self,
        response: requests.Response,
        *,
        extra_secrets: Iterable[str] = (),
    ) -> None:
        if 200 <= response.status_code < 300:
            return

        graph_code: Optional[int] = None
        message = "Falha na API oficial do WhatsApp"
        try:
            body = response.json()
            error = body.get("error", {}) if isinstance(body, dict) else {}
            if isinstance(error, dict):
                graph_code = error.get("code")
                provider_message = self._sanitize_error_text(
                    error.get("message"),
                    extra_secrets=extra_secrets,
                )
                if provider_message:
                    message = provider_message
        except (TypeError, ValueError, requests.RequestException):
            pass

        retryable = response.status_code == 429 or response.status_code >= 500
        raise MetaWhatsAppCloudError(
            message,
            status_code=response.status_code,
            graph_code=graph_code,
            retryable=retryable,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        access_token: Optional[str] = None,
        timeout: Optional[tuple[int, int]] = None,
        sensitive_values: Iterable[str] = (),
        authorization_scheme: str = "Bearer",
        **kwargs: Any,
    ) -> requests.Response:
        token = self._token(access_token)
        clean_path = str(path or "").lstrip("/")
        if not clean_path:
            raise MetaWhatsAppCloudError("Caminho Graph invalido")
        headers = dict(kwargs.pop("headers", {}) or {})
        scheme = str(authorization_scheme or "Bearer").strip()
        if scheme not in {"Bearer", "OAuth"}:
            raise MetaWhatsAppCloudError("Esquema de autorizacao Graph invalido")
        headers["Authorization"] = f"{scheme} {token}"
        try:
            response = self.session.request(
                method,
                f"{self.base_url}/{clean_path}",
                headers=headers,
                timeout=timeout or self.timeout,
                **kwargs,
            )
        except requests.Timeout as exc:
            raise MetaWhatsAppCloudError(
                "Timeout na API oficial do WhatsApp",
                retryable=True,
            ) from exc
        except requests.RequestException as exc:
            raise MetaWhatsAppCloudError(
                "Falha de conexao com a API oficial do WhatsApp",
                retryable=True,
            ) from exc
        self._raise_for_graph_error(
            response,
            extra_secrets=(token, *sensitive_values),
        )
        return response

    @staticmethod
    def _json(response: requests.Response) -> Dict[str, Any]:
        try:
            body = response.json()
        except (TypeError, ValueError) as exc:
            raise MetaWhatsAppCloudError("Resposta invalida da API oficial do WhatsApp") from exc
        if not isinstance(body, dict):
            raise MetaWhatsAppCloudError("Resposta invalida da API oficial do WhatsApp")
        return body

    def exchange_code(self, code: str, redirect_uri: Optional[str] = None) -> Dict[str, Any]:
        """Troca o codigo do Embedded Signup sem colocar segredo em logs."""
        if not self.app_id or not self.app_secret:
            raise MetaWhatsAppCloudError("Aplicativo Meta nao configurado")
        clean_code = str(code or "").strip()
        if not clean_code:
            raise MetaWhatsAppCloudError("Codigo do Embedded Signup nao informado")
        params: Dict[str, Any] = {
            "client_id": self.app_id,
            "client_secret": self.app_secret,
            "code": clean_code,
        }
        # O callback do webhook nao e um redirect OAuth. So enviamos redirect_uri
        # quando o chamador fornece explicitamente o mesmo valor usado no login.
        resolved_redirect = str(redirect_uri or "").strip()
        if resolved_redirect:
            params["redirect_uri"] = resolved_redirect

        # O endpoint OAuth exige client_secret nos parametros. A URL nunca e
        # registrada por este modulo e erros sao sanitizados antes de subir.
        try:
            response = self.session.request(
                "GET",
                f"{self.base_url}/oauth/access_token",
                params=params,
                timeout=self.timeout,
            )
        except requests.Timeout as exc:
            raise MetaWhatsAppCloudError("Timeout ao concluir cadastro Meta", retryable=True) from exc
        except requests.RequestException as exc:
            raise MetaWhatsAppCloudError("Falha ao concluir cadastro Meta", retryable=True) from exc
        self._raise_for_graph_error(response, extra_secrets=(clean_code,))
        payload = self._json(response)
        if not payload.get("access_token"):
            raise MetaWhatsAppCloudError("Meta nao retornou um token de acesso")
        return payload

    def debug_access_token(self, access_token: str) -> Dict[str, Any]:
        """Valida um token server-side e confirma o aplicativo que o emitiu.

        O endpoint oficial exige ``input_token`` como parametro. A requisicao
        nunca e registrada por este modulo e qualquer erro retornado pela Meta
        passa pela sanitizacao central antes de sair daqui.
        """

        token = self._token(access_token)
        if not self.app_id or not self.app_secret:
            raise MetaWhatsAppCloudError("Aplicativo Meta nao configurado")
        return self._json(
            self._request(
                "GET",
                "debug_token",
                access_token=f"{self.app_id}|{self.app_secret}",
                sensitive_values=(token,),
                params={"input_token": token},
            )
        )

    def validate_phone_number(
        self,
        access_token: str,
        phone_number_id: str,
        waba_id: str,
    ) -> Dict[str, Any]:
        """Confirma acesso ao numero e que ele pertence a WABA informada."""
        phone_id = self._phone_id(phone_number_id)
        target_waba = self._waba(waba_id)
        fields = "id,display_phone_number,verified_name,quality_rating,code_verification_status,platform_type,status"
        phone = self._json(
            self._request("GET", phone_id, access_token=access_token, params={"fields": fields})
        )
        owned_numbers = self._json(
            self._request(
                "GET",
                f"{target_waba}/phone_numbers",
                access_token=access_token,
                params={"fields": fields, "limit": 100},
            )
        )
        matches = [
            item
            for item in owned_numbers.get("data", [])
            if isinstance(item, dict) and str(item.get("id")) == phone_id
        ]
        if len(matches) != 1 or str(phone.get("id")) != phone_id:
            raise MetaWhatsAppCloudError("Phone Number ID nao pertence a WABA informada")
        validated = dict(matches[0])
        validated.update({key: value for key, value in phone.items() if value is not None})
        validated["phone_number_id"] = phone_id
        validated["waba_id"] = target_waba
        return validated

    def get_business_profile_picture_url(
        self,
        access_token: str,
        phone_number_id: str,
    ) -> Optional[str]:
        """Busca a foto comercial sem expor a credencial na URL."""

        phone_id = self._phone_id(phone_number_id)
        payload = self._json(
            self._request(
                "GET",
                f"{phone_id}/whatsapp_business_profile",
                access_token=access_token,
                params={"fields": "profile_picture_url"},
                timeout=(
                    min(self.timeout[0], PROFILE_CONNECT_TIMEOUT_SECONDS),
                    min(self.timeout[1], PROFILE_READ_TIMEOUT_SECONDS),
                ),
            )
        )
        profiles = payload.get("data")
        if (
            not isinstance(profiles, list)
            or len(profiles) != 1
            or not isinstance(profiles[0], dict)
        ):
            return None
        return _safe_whatsapp_profile_picture_url(
            profiles[0].get("profile_picture_url"),
            sensitive_values=(access_token,),
        )

    def validate_business_assets(
        self,
        access_token: str,
        business_id: str,
        waba_id: str,
        phone_number_id: str,
    ) -> Dict[str, Any]:
        target_business = str(business_id or "").strip()
        target_waba = self._waba(waba_id)
        validated = self.validate_phone_number(
            access_token=access_token,
            phone_number_id=phone_number_id,
            waba_id=target_waba,
        )
        waba = self._json(
            self._request(
                "GET",
                target_waba,
                access_token=access_token,
                params={
                    "fields": "id,owner_business,owner_business_info",
                },
            )
        )
        if str(waba.get("id") or "").strip() != target_waba:
            raise MetaWhatsAppCloudError(
                "A Meta nao confirmou a conta WhatsApp informada"
            )

        owner_business = waba.get("owner_business")
        owner_business_info = waba.get("owner_business_info")
        owner_candidates = (owner_business, owner_business_info)
        confirmed_business_id = ""
        for candidate in owner_candidates:
            if isinstance(candidate, Mapping):
                confirmed_business_id = str(candidate.get("id") or "").strip()
            elif isinstance(candidate, (str, int)):
                confirmed_business_id = str(candidate).strip()
            if confirmed_business_id:
                break

        if not confirmed_business_id:
            raise MetaWhatsAppCloudError(
                "A Meta nao confirmou o negocio proprietario da conta WhatsApp"
            )
        if confirmed_business_id != target_business:
            raise MetaWhatsAppCloudError(
                "A conta WhatsApp nao pertence ao negocio selecionado"
            )
        validated["business_id"] = confirmed_business_id
        return validated

    def subscribe_app(
        self,
        access_token: str,
        waba_id: str,
        *,
        override_callback_uri: Optional[str] = None,
        verify_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Assina o app e, quando solicitado, isola o callback nesta WABA.

        O override segue no mesmo POST da assinatura para não deixar uma janela
        intermediária usando o callback global. O readback final impede que o
        estado local fique ``subscribed`` sem a entrega ter sido realmente
        direcionada ao endpoint esperado.
        """

        target_waba = self._waba(waba_id)
        callback = str(override_callback_uri or "").strip()
        clean_verify_token = str(verify_token or "").strip()
        if bool(callback) != bool(clean_verify_token):
            raise MetaWhatsAppCloudError(
                "Callback alternativo e token de verificacao devem ser informados juntos"
            )
        if callback:
            parsed_callback = urlparse(callback)
            if (
                parsed_callback.scheme.lower() != "https"
                or not parsed_callback.hostname
                or parsed_callback.username
                or parsed_callback.password
                or parsed_callback.fragment
            ):
                raise MetaWhatsAppCloudError(
                    "Callback alternativo da Meta deve ser uma URL HTTPS valida"
                )
            if not self.app_id:
                raise MetaWhatsAppCloudError("Aplicativo Meta nao configurado")

        subscription_path = f"{target_waba}/subscribed_apps"
        if not callback:
            return self._json(
                self._request(
                    "POST",
                    subscription_path,
                    access_token=access_token,
                )
            )

        subscription = self._json(
            self._request(
                "POST",
                subscription_path,
                access_token=access_token,
                sensitive_values=(clean_verify_token,),
                json={
                    "override_callback_uri": callback,
                    "verify_token": clean_verify_token,
                },
            )
        )
        if subscription.get("success") is not True and not isinstance(
            subscription.get("data"),
            list,
        ):
            raise MetaWhatsAppCloudError(
                "A Meta nao confirmou a assinatura do aplicativo na WABA"
            )

        subscriptions = self._json(
            self._request(
                "GET",
                subscription_path,
                access_token=access_token,
                params={
                    "fields": (
                        "whatsapp_business_api_data{id,name},"
                        "override_callback_uri"
                    ),
                    "limit": 100,
                },
            )
        )
        matches = []
        for item in subscriptions.get("data", []):
            if not isinstance(item, Mapping):
                continue
            app_data = item.get("whatsapp_business_api_data")
            app_data = app_data if isinstance(app_data, Mapping) else {}
            if str(app_data.get("id") or "").strip() == self.app_id:
                matches.append(item)
        if len(matches) != 1 or str(
            matches[0].get("override_callback_uri") or ""
        ).strip() != callback:
            raise MetaWhatsAppCloudError(
                "A Meta nao confirmou o callback alternativo desta WABA"
            )
        return {
            "success": True,
            "override_callback_uri": callback,
        }

    def register_phone_number(
        self,
        access_token: str,
        phone_number_id: str,
        pin: str,
    ) -> Dict[str, Any]:
        clean_pin = str(pin or "").strip()
        if not re.fullmatch(r"\d{6}", clean_pin):
            raise MetaWhatsAppCloudError("PIN deve conter exatamente 6 digitos")
        return self._json(
            self._request(
                "POST",
                f"{self._phone_id(phone_number_id)}/register",
                access_token=access_token,
                json={"messaging_product": "whatsapp", "pin": clean_pin},
            )
        )

    def get_phone_status(self) -> Dict[str, Any]:
        fields = "id,display_phone_number,verified_name,quality_rating,code_verification_status,platform_type,status,throughput"
        return self._json(
            self._request("GET", self._phone_id(), params={"fields": fields})
        )

    def _send_message(self, to: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        phone = _digits_only(to)
        if not phone:
            raise MetaWhatsAppCloudError("Telefone de destino invalido")
        body: Dict[str, Any] = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": phone,
        }
        body.update(dict(payload))
        result = self._json(
            self._request("POST", f"{self._phone_id()}/messages", json=body)
        )
        messages = result.get("messages")
        first_message = messages[0] if isinstance(messages, list) and messages else {}
        provider_message_id = (
            str(first_message.get("id") or "").strip()
            if isinstance(first_message, Mapping)
            else ""
        )
        if not provider_message_id:
            raise MetaWhatsAppCloudError(
                "A Meta nao retornou o ID da mensagem enviada"
            )
        # Compatibilidade com os chamadores legados da abstracao unificada.
        result.setdefault("id", provider_message_id)
        result.setdefault("messageId", provider_message_id)
        result.setdefault("provider", "meta_cloud")
        return result

    def send_text(
        self,
        to: str,
        text: str,
        *,
        reply_to: Optional[str] = None,
        preview_url: bool = False,
    ) -> Dict[str, Any]:
        message = str(text or "")
        if not message:
            raise MetaWhatsAppCloudError("Mensagem de texto vazia")
        payload: Dict[str, Any] = {
            "type": "text",
            "text": {"body": message, "preview_url": bool(preview_url)},
        }
        if reply_to:
            payload["context"] = {"message_id": str(reply_to)}
        return self._send_message(to, payload)

    def upload_media(self, content: bytes, mimetype: str, filename: str) -> str:
        if not content:
            raise MetaWhatsAppCloudError("Midia vazia")
        clean_mimetype = str(mimetype or "application/octet-stream").split(";", 1)[0]
        files = {"file": (_safe_filename(filename, mimetype=clean_mimetype), content, clean_mimetype)}
        response = self._json(
            self._request(
                "POST",
                f"{self._phone_id()}/media",
                data={"messaging_product": "whatsapp"},
                files=files,
                timeout=(self.timeout[0], DEFAULT_MEDIA_READ_TIMEOUT_SECONDS),
            )
        )
        media_id = str(response.get("id") or "").strip()
        if not media_id:
            raise MetaWhatsAppCloudError("Meta nao retornou o ID da midia")
        return media_id

    def _send_uploaded_media(
        self,
        *,
        to: str,
        media_type: str,
        content: bytes,
        mimetype: str,
        filename: str,
        caption: Optional[str] = None,
        voice: bool = False,
        before_provider_request: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Any]:
        media_id = self.upload_media(content, mimetype, filename)
        media_payload: Dict[str, Any] = {"id": media_id}
        if caption and media_type in {"image", "video", "document"}:
            media_payload["caption"] = str(caption)
        if media_type == "document":
            media_payload["filename"] = _safe_filename(filename, mimetype=mimetype)
        if (
            media_type == "audio"
            and voice
            and _is_ogg_opus_voice(content, mimetype)
        ):
            media_payload["voice"] = True
        if (
            before_provider_request is not None
            and before_provider_request() is False
        ):
            raise MetaWhatsAppCloudError("provider request authorization denied")
        return self._send_message(
            to,
            {"type": media_type, media_type: media_payload},
        )

    def send_image(
        self,
        to: str,
        content: bytes,
        mimetype: str,
        filename: str = "image",
        caption: Optional[str] = None,
        before_provider_request: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Any]:
        return self._send_uploaded_media(
            to=to,
            media_type="image",
            content=content,
            mimetype=mimetype,
            filename=filename,
            caption=caption,
            before_provider_request=before_provider_request,
        )

    def send_audio(
        self,
        to: str,
        content: bytes,
        mimetype: str,
        filename: str = "audio",
        *,
        voice: bool = False,
        before_provider_request: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Any]:
        return self._send_uploaded_media(
            to=to,
            media_type="audio",
            content=content,
            mimetype=mimetype,
            filename=filename,
            voice=voice,
            before_provider_request=before_provider_request,
        )

    def send_video(
        self,
        to: str,
        content: bytes,
        mimetype: str,
        filename: str = "video",
        caption: Optional[str] = None,
        before_provider_request: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Any]:
        return self._send_uploaded_media(
            to=to,
            media_type="video",
            content=content,
            mimetype=mimetype,
            filename=filename,
            caption=caption,
            before_provider_request=before_provider_request,
        )

    def send_document(
        self,
        to: str,
        content: bytes,
        mimetype: str,
        filename: str,
        caption: Optional[str] = None,
        before_provider_request: Optional[Callable[[], Any]] = None,
    ) -> Dict[str, Any]:
        return self._send_uploaded_media(
            to=to,
            media_type="document",
            content=content,
            mimetype=mimetype,
            filename=filename,
            caption=caption,
            before_provider_request=before_provider_request,
        )

    @staticmethod
    def _meta_contact(contact: Mapping[str, Any]) -> Dict[str, Any]:
        display_name = str(
            contact.get("fullName")
            or contact.get("displayName")
            or contact.get("name")
            or "Contato"
        )
        raw_phones = (
            contact.get("phones")
            or contact.get("phone")
            or contact.get("phoneNumber")
            or contact.get("whatsappId")
            or []
        )
        if isinstance(raw_phones, (str, int)):
            raw_phones = [raw_phones]
        phones = []
        for raw_phone in raw_phones if isinstance(raw_phones, Iterable) else []:
            value = (
                raw_phone.get("phone")
                or raw_phone.get("phoneNumber")
                or raw_phone.get("whatsappId")
                or raw_phone.get("wa_id")
            ) if isinstance(raw_phone, Mapping) else raw_phone
            digits = _digits_only(value)
            if digits:
                phones.append({"phone": digits, "type": "CELL"})
        if not phones:
            raise MetaWhatsAppCloudError("Contato sem telefone valido")
        return {
            "name": {"formatted_name": display_name, "first_name": display_name},
            "phones": phones,
        }

    def send_contacts(
        self,
        to: str,
        contacts: Iterable[Mapping[str, Any]],
        *,
        reply_to: Optional[str] = None,
    ) -> Dict[str, Any]:
        normalized = [self._meta_contact(contact) for contact in contacts]
        if not normalized:
            raise MetaWhatsAppCloudError("Contato nao informado")
        payload: Dict[str, Any] = {"type": "contacts", "contacts": normalized}
        if reply_to:
            payload["context"] = {"message_id": str(reply_to)}
        return self._send_message(to, payload)

    def send_reaction(self, to: str, message_id: str, emoji: str) -> Dict[str, Any]:
        target = str(message_id or "").strip()
        if not target:
            raise MetaWhatsAppCloudError("Mensagem alvo da reacao nao informada")
        return self._send_message(
            to,
            {"type": "reaction", "reaction": {"message_id": target, "emoji": str(emoji or "")}},
        )

    def send_template(
        self,
        to: str,
        template_name: str,
        language_code: str,
        components: Optional[list[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        template: Dict[str, Any] = {
            "name": str(template_name or "").strip(),
            "language": {"code": str(language_code or "").strip()},
        }
        if not template["name"] or not template["language"]["code"]:
            raise MetaWhatsAppCloudError("Template ou idioma nao informado")
        if components:
            template["components"] = components
        return self._send_message(to, {"type": "template", "template": template})

    def create_message_template(
        self,
        template: Mapping[str, Any],
    ) -> Dict[str, Any]:
        """Submete um template para revisao na WABA ativa.

        A validacao de negocio e feita no service. O cliente mantem somente o
        contrato estrito com a Graph e nao inclui credenciais no payload/URL.
        """

        payload = dict(template or {})
        if not payload:
            raise MetaWhatsAppCloudError("Template nao informado")
        sensitive_handles: list[str] = []
        components = payload.get("components")
        for component in components if isinstance(components, list) else []:
            if not isinstance(component, Mapping):
                continue
            example = component.get("example")
            if not isinstance(example, Mapping):
                continue
            handles = example.get("header_handle")
            if isinstance(handles, list):
                sensitive_handles.extend(
                    str(handle) for handle in handles if str(handle or "").strip()
                )
        return self._json(
            self._request(
                "POST",
                f"{self._waba()}/message_templates",
                json=payload,
                sensitive_values=tuple(sensitive_handles),
            )
        )

    def upload_template_sample(
        self,
        content: bytes,
        mimetype: str,
        filename: str,
    ) -> str:
        """Envia uma amostra via Resumable Upload e devolve o header handle.

        O identificador da sessao e reutilizado apenas como caminho opaco no
        host fixo da Graph; URLs devolvidas pelo provedor nunca sao seguidas.
        """

        if not content:
            raise MetaWhatsAppCloudError("Amostra de midia vazia")
        if not self.app_id:
            raise MetaWhatsAppCloudError("Aplicativo Meta nao configurado")
        clean_mimetype = str(mimetype or "").split(";", 1)[0].strip().lower()
        if not clean_mimetype:
            raise MetaWhatsAppCloudError("Tipo da amostra de midia nao informado")
        clean_filename = _safe_filename(filename, mimetype=clean_mimetype)[
            :MAX_TEMPLATE_UPLOAD_FILENAME_LENGTH
        ]
        session_payload = self._json(
            self._request(
                "POST",
                f"{self.app_id}/uploads",
                params={
                    "file_name": clean_filename,
                    "file_length": len(content),
                    "file_type": clean_mimetype,
                },
            )
        )
        upload_session_id = str(session_payload.get("id") or "").strip()
        decoded_upload_session_id = unquote(upload_session_id)
        if (
            not upload_session_id.startswith("upload:")
            or len(upload_session_id) > 2048
            or not re.fullmatch(
                r"upload:[A-Za-z0-9._~:%?=&+\-]+",
                upload_session_id,
            )
            or any(character in upload_session_id for character in ("/", "\\", "#"))
            or "://" in decoded_upload_session_id
            or any(
                character in decoded_upload_session_id
                for character in ("/", "\\", "#")
            )
            or any(
                character.isspace() or ord(character) < 32 or ord(character) == 127
                for character in decoded_upload_session_id
            )
        ):
            raise MetaWhatsAppCloudError(
                "Meta retornou uma sessao de upload da amostra invalida"
            )
        upload_secrets = [upload_session_id]
        if "?" in upload_session_id:
            for pair in upload_session_id.split("?", 1)[1].split("&"):
                raw_value = pair.partition("=")[2]
                if raw_value:
                    upload_secrets.extend(
                        (
                            raw_value,
                            unquote(raw_value),
                            unquote(raw_value).replace("+", " "),
                        )
                    )
        upload_payload = self._json(
            self._request(
                "POST",
                upload_session_id,
                headers={
                    "file_offset": "0",
                    "Content-Type": clean_mimetype,
                },
                data=content,
                authorization_scheme="OAuth",
                sensitive_values=tuple(upload_secrets),
                timeout=(self.timeout[0], DEFAULT_MEDIA_READ_TIMEOUT_SECONDS),
            )
        )
        raw_handle = upload_payload.get("h")
        handle = raw_handle if isinstance(raw_handle, str) else ""
        if (
            not handle.strip()
            or len(handle) > 4096
            or any(ord(character) < 32 or ord(character) == 127 for character in handle)
        ):
            raise MetaWhatsAppCloudError(
                "Meta retornou um identificador de amostra invalido"
            )
        return handle

    def list_message_templates(
        self,
        *,
        status: Optional[str] = None,
    ) -> list[Dict[str, Any]]:
        """Lista templates da WABA sem seguir URLs de paginacao da Graph.

        A URL ``paging.next`` pode carregar parametros sensiveis. Por isso a
        paginacao reutiliza somente o cursor opaco ``after`` na mesma edge.
        """

        templates: list[Dict[str, Any]] = []
        after = ""
        fields = (
            "id,name,status,category,language,parameter_format,components,rejected_reason"
        )
        requested_status = str(status or "").strip().upper()

        for _ in range(MAX_TEMPLATE_PAGES):
            params: Dict[str, Any] = {
                "fields": fields,
                "limit": MAX_TEMPLATES_PER_PAGE,
            }
            if after:
                params["after"] = after
            payload = self._json(
                self._request(
                    "GET",
                    f"{self._waba()}/message_templates",
                    params=params,
                )
            )
            page = payload.get("data")
            if not isinstance(page, list):
                raise MetaWhatsAppCloudError(
                    "Meta retornou uma lista de templates invalida"
                )
            for item in page:
                if not isinstance(item, dict):
                    continue
                item_status = str(item.get("status") or "").strip().upper()
                if requested_status and item_status != requested_status:
                    continue
                templates.append(dict(item))

            paging = payload.get("paging")
            paging = paging if isinstance(paging, Mapping) else {}
            cursors = paging.get("cursors")
            cursors = cursors if isinstance(cursors, Mapping) else {}
            next_after = (
                str(cursors.get("after") or "").strip()
                if paging.get("next")
                else ""
            )
            if not next_after or next_after == after:
                return templates
            after = next_after

        raise MetaWhatsAppCloudError(
            "A listagem de templates excedeu o limite de paginacao"
        )

    def mark_as_read(self, message_id: str) -> Dict[str, Any]:
        target = str(message_id or "").strip()
        if not target:
            raise MetaWhatsAppCloudError("Message ID nao informado")
        return self._json(
            self._request(
                "POST",
                f"{self._phone_id()}/messages",
                json={
                    "messaging_product": "whatsapp",
                    "status": "read",
                    "message_id": target,
                },
            )
        )

    def download_media(self, media_id: str) -> MetaMediaDownload:
        target = str(media_id or "").strip()
        if not target:
            raise MetaWhatsAppCloudError("Media ID nao informado")
        metadata = self._json(self._request("GET", target))
        media_url = str(metadata.get("url") or "").strip()
        parsed = urlparse(media_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise MetaWhatsAppCloudError("Meta retornou uma URL de midia invalida")

        token = self._token()
        try:
            response = self.session.request(
                "GET",
                media_url,
                headers={"Authorization": f"Bearer {token}"},
                timeout=(self.timeout[0], DEFAULT_MEDIA_READ_TIMEOUT_SECONDS),
                stream=True,
            )
        except requests.Timeout as exc:
            raise MetaWhatsAppCloudError("Timeout ao baixar midia da Meta", retryable=True) from exc
        except requests.RequestException as exc:
            raise MetaWhatsAppCloudError("Falha ao baixar midia da Meta", retryable=True) from exc
        self._raise_for_graph_error(response, extra_secrets=(token,))

        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_MEDIA_DOWNLOAD_BYTES:
                raise MetaWhatsAppCloudError("Midia da Meta excede o limite permitido")
            chunks.append(chunk)
        mimetype = str(
            metadata.get("mime_type")
            or response.headers.get("Content-Type")
            or "application/octet-stream"
        ).split(";", 1)[0]
        filename = _safe_filename(f"{target}", mimetype=mimetype)
        return MetaMediaDownload(content=b"".join(chunks), mimetype=mimetype, filename=filename)


def build_meta_inbound_envelope(
    message: Mapping[str, Any],
    *,
    contact_name: str = "",
    phone_number_id: str = "",
) -> Dict[str, Any]:
    """Converte uma mensagem Cloud API no envelope aceito pelo worker legado.

    O corpo retornado nao contem token. Midia ainda contem apenas o ``media_id``
    e sera baixada, autenticada, dentro do worker.
    """
    message_id = str(message.get("id") or "").strip()
    sender_phone = _digits_only(message.get("from"))
    timestamp = str(message.get("timestamp") or "")
    raw_type = str(message.get("type") or "").strip().lower()
    payload_type = raw_type
    body = ""
    media_id = ""
    media_mimetype = ""
    media_filename = ""
    message_data: Dict[str, Any] = {}

    if raw_type == "text":
        payload_type = "chat"
        body = str((message.get("text") or {}).get("body") or "")
    elif raw_type in {"image", "audio", "video", "document", "sticker"}:
        media = message.get(raw_type)
        media = media if isinstance(media, Mapping) else {}
        media_id = str(media.get("id") or "").strip()
        media_mimetype = str(media.get("mime_type") or "").strip()
        media_filename = str(media.get("filename") or "").strip()
        body = str(media.get("caption") or media_filename or "")
        if raw_type == "sticker":
            payload_type = "sticker"
    elif raw_type == "contacts":
        payload_type = "vcard"
        contacts = message.get("contacts")
        contacts = contacts if isinstance(contacts, list) else []
        first = contacts[0] if contacts and isinstance(contacts[0], Mapping) else {}
        name = first.get("name") if isinstance(first, Mapping) else {}
        name = name if isinstance(name, Mapping) else {}
        display_name = str(name.get("formatted_name") or name.get("first_name") or "Contato")
        phones = first.get("phones") if isinstance(first, Mapping) else []
        phones = phones if isinstance(phones, list) else []
        phone = ""
        if phones and isinstance(phones[0], Mapping):
            phone = _digits_only(phones[0].get("wa_id") or phones[0].get("phone"))
        vcard = "BEGIN:VCARD\nVERSION:3.0\n"
        vcard += f"FN:{display_name}\n"
        if phone:
            vcard += f"TEL;type=CELL;waid={phone}:+{phone}\n"
        vcard += "END:VCARD"
        body = display_name
        message_data["contactMessage"] = {
            "displayName": display_name,
            "vcard": vcard,
        }
    elif raw_type in {"button", "interactive"}:
        payload_type = "chat"
        if raw_type == "button":
            button = message.get("button")
            button = button if isinstance(button, Mapping) else {}
            body = str(button.get("text") or button.get("payload") or "")
        else:
            interactive = message.get("interactive")
            interactive = interactive if isinstance(interactive, Mapping) else {}
            reply = interactive.get("button_reply") or interactive.get("list_reply") or {}
            reply = reply if isinstance(reply, Mapping) else {}
            body = str(reply.get("title") or reply.get("id") or "")
    else:
        payload_type = raw_type or "unsupported"

    context = message.get("context")
    context = context if isinstance(context, Mapping) else {}
    reply_to = None
    if context.get("id"):
        reply_to = {
            "id": str(context.get("id")),
            "participant": str(context.get("from") or sender_phone),
            "body": "",
        }

    referral = message.get("referral")
    referral = referral if isinstance(referral, Mapping) else {}
    if referral:
        message_data.setdefault("extendedTextMessage", {})["contextInfo"] = {
            "externalAdReply": {
                "sourceID": referral.get("source_id") or referral.get("ctwa_clid"),
                "sourceURL": referral.get("source_url"),
                "sourceType": referral.get("source_type") or "ad",
                "sourceApp": "facebook",
                "thumbnailURL": referral.get("thumbnail_url") or referral.get("media_url"),
                "title": referral.get("headline"),
                "body": referral.get("body"),
            }
        }

    payload: Dict[str, Any] = {
        "id": message_id,
        "from": sender_phone,
        "to": str(phone_number_id or ""),
        "fromMe": False,
        "body": body,
        "caption": body if raw_type in {"image", "video", "document"} else "",
        "type": payload_type,
        "timestamp": timestamp,
        "source": "meta_cloud",
        "_data": {
            "Info": {
                "PushName": str(contact_name or sender_phone),
                "MediaType": payload_type,
            },
            "Message": message_data,
        },
    }
    if reply_to:
        payload["replyTo"] = reply_to
    if media_id:
        payload["meta_media_id"] = media_id
        payload["meta_media_mimetype"] = media_mimetype
        payload["meta_media_filename"] = media_filename

    return {
        "event": "message",
        "provider": "meta_cloud",
        "payload": payload,
    }


def materialize_meta_inbound_media(
    envelope: Dict[str, Any],
    *,
    client: MetaWhatsAppCloudClient,
    company_id: int,
    media_directory: Optional[str] = None,
) -> Dict[str, Any]:
    """Baixa midia Cloud API de forma autenticada e injeta uma URL local."""
    payload = envelope.get("payload")
    payload = payload if isinstance(payload, dict) else {}
    media_id = str(payload.get("meta_media_id") or "").strip()
    if not media_id:
        return envelope

    downloaded = client.download_media(media_id)
    requested_mimetype = str(payload.get("meta_media_mimetype") or "").strip()
    mimetype = requested_mimetype or downloaded.mimetype
    requested_filename = str(payload.get("meta_media_filename") or "").strip()
    filename = _safe_filename(requested_filename or downloaded.filename, mimetype=mimetype)
    safe_message_id = re.sub(r"[^A-Za-z0-9._-]", "_", str(payload.get("id") or media_id))[:120]
    media_root = Path(media_directory).resolve() if media_directory else None
    final_name = _safe_filename(f"{safe_message_id}_{filename}", mimetype=mimetype)
    final_path = store_meta_whatsapp_media(
        int(company_id),
        final_name,
        downloaded.content,
        media_root=media_root,
    )

    payload["media"] = {
        "url": build_meta_whatsapp_media_url(int(company_id), final_name),
        "mimetype": mimetype,
        "filename": filename,
        "filesize": len(downloaded.content),
    }
    payload.pop("meta_media_id", None)
    payload.pop("meta_media_mimetype", None)
    payload.pop("meta_media_filename", None)
    envelope["payload"] = payload
    return envelope
