"""Shared conversation guarantees. Configuration is data, never a routing authority."""
from __future__ import annotations

import copy
import re
import unicodedata
from datetime import datetime
from typing import Any

HUMAN_TOOL = "human_handoff.create_task"
HISTORY_PREFIX = "[Mensagem histórica; "


def folded(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", value.lower()) if not unicodedata.combining(c))


def explicit_human_request(message: str) -> bool:
    """Conservative fallback for direct requests, not product questions or refusals."""
    text = folded(message).strip()
    if re.search(r"\b(nao|nunca|sem|don't|do not)\b", text):
        return False
    text = re.sub(r"^(?:(?:oi|ola|sim|ok|por favor|antes|eu)[,!. ]+)*", "", text)
    return bool(re.match(
        r"(?:quero|preciso|gostaria|prefiro)\s+(?:de\s+)?(?:falar|conversar|ser atendid[oa])\s+(?:com|por)\s+(?:o |a |um |uma |seu |sua )*(?:atendente|atendimento humano|humano|pessoa|equipe humana)\b"
        r"|(?:me transfira|transfira-me|pode me transferir|me encaminhe)\s+(?:para|pro|pra)\s+(?:o |a |um |uma )*(?:humano|atendente|atendimento humano|pessoa)\b"
        r"|(?:i want|i need|i would like) to (?:speak|talk) (?:to|with) (?:a |an )?(?:human|person|human agent)\b", text))


def handoff_claim(message: str) -> bool:
    if not re.search(r"\b(human[oa]|atendente|equipe|pessoa)\b", folded(message)):
        return False
    return bool(re.search(r"\b(?:vou (?:te |lhe |encaminhar |transferir )*(?:transferir|encaminhar)|(?:ja )?(?:transferi|encaminhei)|(?:a equipe|um atendente) (?:humana )?vai assumir)\b", folded(message)))


def workforce_handoff_contract(data: dict[str, Any]) -> tuple[list[str], list[str], dict[str, list[dict[str, Any]]]]:
    """Validate graph destinations and derive assignments from the actual queue nodes."""
    raw_nodes = data.get("nodes") or []
    nodes = {str(n.get("id")): n.get("data", {}) for n in raw_nodes if isinstance(n, dict) and isinstance(n.get("data"), dict)}
    edges = [e for e in (data.get("edges") or []) if isinstance(e, dict)]
    configs = data.get("agent_configs") or {}
    errors: list[str] = []
    warnings: list[str] = []
    routes: dict[str, list[dict[str, Any]]] = {}
    reachable: set[str] = set()
    human_keys = [str(n.get("key") or "") for n in nodes.values() if n.get("kind") == "human"]
    if len(human_keys) != len(set(human_keys)):
        errors.append("As filas humanas precisam ter chaves únicas.")
    if len(nodes) != len(raw_nodes):
        errors.append("Os nós precisam ter identificadores únicos e dados válidos.")
    if any(str(e.get("source")) not in nodes or str(e.get("target")) not in nodes for e in edges):
        errors.append("Há conexões apontando para nós inexistentes.")
    for node_id, node in nodes.items():
        if node.get("kind") == "human":
            continue
        key = str(node.get("key") or "")
        config = configs.get(key) or {}
        if not isinstance(config, dict):
            errors.append(f"{key}: configuração de agente inválida.")
            continue
        tools = config.get("tools") or []
        if not isinstance(tools, list):
            errors.append(f"{key}: lista de ferramentas inválida.")
            continue
        enabled = any(isinstance(t, dict) and t.get("id") == HUMAN_TOOL and t.get("enabled", True) for t in tools)
        targets = []
        for edge in edges:
            target = nodes.get(str(edge.get("target")))
            if str(edge.get("source")) != node_id or not target or target.get("kind") != "human":
                continue
            queue_key = str(target.get("key") or "").strip()
            if not queue_key:
                errors.append(f"{key}: fila humana conectada sem chave válida.")
                continue
            if enabled:
                reachable.add(str(edge.get("target")))
            assignment = target.get("humanQueue") or {}
            if not isinstance(assignment, dict):
                errors.append(f"{key}: configuração da fila humana inválida.")
                continue
            targets.append({"queue_key": queue_key, "queue_name": target.get("name") or queue_key,
                            "when": (edge.get("data") or {}).get("rule") if isinstance(edge.get("data"), dict) else edge.get("label") or "",
                            "assignment": copy.deepcopy(assignment)})
        routes[key] = targets if enabled else []
        if enabled and not targets:
            errors.append(f"{key}: conecte uma fila humana válida antes de habilitar a ferramenta de transferência.")
        for tool in tools:
            if not isinstance(tool, dict) or tool.get("id") != HUMAN_TOOL or not enabled:
                continue
            metadata = config.get("metadata") if isinstance(config.get("metadata"), dict) else {}
            tool_settings = metadata.get("tool_settings") if isinstance(metadata.get("tool_settings"), dict) else {}
            settings = tool.get("settings") or tool_settings.get(HUMAN_TOOL) or {}
            if not isinstance(settings, dict):
                errors.append(f"{key}: opções da ferramenta de transferência inválidas.")
                continue
            declared = settings.get("targets", metadata.get("human_handoff_targets", [])) or []
            if not isinstance(declared, list):
                errors.append(f"{key}: lista de destinos inválida.")
                continue
            allowed = {t["queue_key"] for t in targets}
            if any(not isinstance(t, dict) or (t.get("queue_key") or t.get("key")) not in allowed for t in declared):
                errors.append(f"{key}: destino de transferência não pertence às filas conectadas deste agente.")
    for node_id, node in nodes.items():
        if node.get("kind") == "human" and node_id not in reachable:
            warnings.append(f"Fila humana '{node.get('name') or node.get('key') or node_id}' sem agente conectado com transferência habilitada.")
    return errors, warnings, routes


def safe_workforce_handoff_configs(data: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Old invalid configurations keep serving, with only invalid handoff tools disabled."""
    errors, warnings, routes = workforce_handoff_contract(data)
    configs = copy.deepcopy(data.get("agent_configs") or {})
    for key, config in configs.items():
        if not isinstance(config, dict):
            continue
        targets = routes.get(key, [])
        for tool in config.get("tools") or []:
            if not isinstance(tool, dict) or tool.get("id") != HUMAN_TOOL:
                continue
            tool["settings"] = {**(tool.get("settings") if isinstance(tool.get("settings"), dict) else {}), "targets": targets}
            if not targets:
                tool["enabled"] = False
        config.setdefault("metadata", {})["human_handoff_targets"] = targets
    return configs, errors + warnings


def historical_message(content: str, timestamp: Any = None) -> str:
    """Timestamp must come from the original message, never a bootstrap/import clock."""
    if content.startswith(HISTORY_PREFIX):
        return content
    when = timestamp.isoformat() if isinstance(timestamp, datetime) else str(timestamp or "").strip()
    return f"{HISTORY_PREFIX}data original: {when or 'desconhecida'}]\n{content}"


def followup_clarification(message: str, now_local: datetime) -> str | None:
    """Do not allow a model-generated ISO timestamp to hide ambiguous user wording."""
    text = folded(message)
    has_date = bool(re.search(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}(?:/\d{2,4})?)\b", text))
    if not has_date and now_local.hour < 6 and re.search(r"\bamanha\b", text) and re.search(r"\b(manha|cedo)\b", text.replace("amanha", "")):
        return "Confirme a data exata com o lead: 'amanhã pela manhã' durante a madrugada pode se referir a duas datas. Não agende nem confirme antes da resposta."
    if re.search(r"\b(manha|tarde|noite|cedo)\b", text.replace("amanha", "")) and not re.search(r"\b(?:\d{1,2}:\d{2}|\d{1,2}h(?:\d{2})?|(?:as|pelas) \d{1,2}(?: horas)?)\b", text):
        return "O lead informou apenas um período. Confirme o horário exato antes de agendar; não escolha um horário por conta própria."
    return None
