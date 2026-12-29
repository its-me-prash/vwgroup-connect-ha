# Copyright 2026 Prash Balan (@its-me-prash) — GNU AGPL v3.0-or-later
# SPDX-License-Identifier: AGPL-3.0-or-later
"""LLM tools for VW Group Connect — expose Škoda's in-car AI "Laura" and the key
Škoda commands to ANY Home Assistant conversation agent.

One ``Tool`` per capability lands in an ``APIInstance.tools`` list, and every
agent — HA's built-in Assist in LLM mode, OpenAI, Anthropic/Claude, Google
Generative AI, Ollama — consumes that identical list through the shared
``conversation.ChatLog`` (each converts the tool's ``vol.Schema`` with the same
``voluptuous_openapi.convert(..., custom_serializer=llm.selector_serializer)``).
What a tool returns is fed back to the model as the tool result — which is
exactly what lets an agent read Laura's ``summary`` and then call
``vag_connect__skoda_send_destination`` with the chosen stop. On HA 2026.10+
that payload travels inside a ``llm.ToolResult``; on older builds it is the bare
dict those builds expect (see ``_tool_result``).

Two entry points share one ``_TOOL_CLASSES`` list:

* ``async_get_tools`` — the HA 2026.8+ ``llm`` platform contract. Folds our tools
  into the default "assist" API every agent already selects (zero user config).
  Guarded so it is simply inert on any HA build without the ``LLMTools`` contract.
* ``VagConnectLLMAPI`` — a custom ``llm.API`` registered via
  ``llm.async_register_api`` in ``__init__``. Works on every current HA version;
  the user selects "VW Group Connect" under the agent's *Control Home Assistant*
  option. This is the version-robust floor.

Read-only ``ask_assistant`` is advisory (route/charging planning + product Q&A);
it never actuates the car. The command tools are thin wrappers over the existing
services, so HA's own permission/exposure model still applies.
"""
from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, llm

from ._vol import vol

from .const import CONF_BRAND, DOMAIN

# b13 — HA 2026.9 requires llm tool names to be prefixed with "{domain}__"
# (warns 2026.9, hard-breaks 2027.3 for the async_get_tools/Assist path). The
# tool names AND every in-prompt/in-description cross-reference use the prefixed
# form so the model's tool-chaining hints still match the registered names.
_PROMPT = (
    "This home has a Škoda vehicle. For Škoda EV route or charging planning, or "
    "MyŠkoda product questions, use vag_connect__skoda_ask_assistant (the in-car "
    "AI 'Laura') — it returns a text summary you can act on. If Laura or the user "
    "settles on a destination, push it to the car with "
    "vag_connect__skoda_send_destination. To set a location-specific charge "
    "target, use vag_connect__skoda_set_location_target_soc. Always pass the "
    "vehicle's VIN."
)


def _tool_result(data: dict[str, Any]) -> Any:
    """Wrap a tool's payload the way the INSTALLED HA expects it.

    b24 — HA 2026.10 deprecated returning a bare JSON object from a tool
    ("returns a JSON object from a tool, which is deprecated; return a
    ToolResult instead", ``breaks_in_ha_version="2027.11.0"``). Until then
    ``APIInstance.async_call_tool`` wraps a dict into ``ToolResult`` itself and
    logs the deprecation for custom integrations on every single tool call.

    Looked up rather than imported, because ``ToolResult`` does not exist on the
    older builds this module is the version-robust floor for — the same reason
    ``_selector_serializer`` below resolves its callable by name.
    """
    tool_result = getattr(llm, "ToolResult", None)
    if tool_result is None:
        return data
    return tool_result(data=data)


class _ServiceTool(llm.Tool):
    """Base tool that calls a vag_connect service (optionally returning its data)."""

    # b24 — HA 2026.10 reports every LLM tool that does not name the integration
    # providing it ("provides the LLM tool <name> without an integration",
    # breaking in 2027.10). HA can derive the domain and even writes it back
    # afterwards, but it logs the deprecation each time an APIInstance is built;
    # naming it here also keeps ``APIInstance.__post_init__`` from reaching for
    # HA's frame helper at all. Harmless on builds whose Tool has no such field.
    integration = DOMAIN

    _service: str = ""
    _return_response: bool = False

    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> Any:
        result = await hass.services.async_call(
            DOMAIN,
            self._service,
            dict(tool_input.tool_args),
            blocking=True,
            return_response=self._return_response,
            context=llm_context.context,
        )
        if self._return_response:
            return _tool_result({"success": True, **(result or {})})
        return _tool_result({"success": True})


class AskAssistantTool(_ServiceTool):
    """Laura — the MyŠkoda in-car AI assistant (read-only advisory)."""

    name = "vag_connect__skoda_ask_assistant"
    description = (
        "Ask the MyŠkoda in-car AI assistant 'Laura' about EV route/charging "
        "planning or Škoda product questions for one vehicle. Read-only advisory "
        "— it cannot control the car. Returns a text 'summary' you can act on "
        "(e.g. then call vag_connect__skoda_send_destination) plus a 'session_id'; "
        "pass that session_id back to continue the same conversation."
    )
    parameters = vol.Schema(
        {
            vol.Required("vin"): cv.string,
            vol.Required("prompt"): cv.string,
            vol.Optional("timezone"): cv.string,
            vol.Optional("session_id"): cv.string,
        }
    )
    _service = "ask_assistant"
    _return_response = True


class SendDestinationTool(_ServiceTool):
    """Push a navigation destination to the Škoda infotainment."""

    name = "vag_connect__skoda_send_destination"
    description = (
        "Send a navigation destination (coordinates + name) to the car's "
        "infotainment so it appears as the next destination."
    )
    parameters = vol.Schema(
        {
            vol.Required("vin"): cv.string,
            vol.Required("latitude"): vol.Coerce(float),
            vol.Required("longitude"): vol.Coerce(float),
            vol.Required("name"): cv.string,
        }
    )
    _service = "send_destination"


class SetLocationTargetSocTool(_ServiceTool):
    """Set the target state of charge for one charging profile (per-location)."""

    name = "vag_connect__skoda_set_location_target_soc"
    description = (
        "Set the target charge level (percent) for a specific charging profile — "
        "e.g. the profile active at the car's current location. profile_id comes "
        "from the charging-profiles sensor."
    )
    parameters = vol.Schema(
        {
            vol.Required("vin"): cv.string,
            vol.Required("profile_id"): vol.Coerce(int),
            vol.Required("target"): vol.All(vol.Coerce(int), vol.Range(20, 100)),
        }
    )
    _service = "set_location_target_soc"


_TOOL_CLASSES: list[type[_ServiceTool]] = [
    AskAssistantTool,
    SendDestinationTool,
    SetLocationTargetSocTool,
]


def _build_tools() -> list[llm.Tool]:
    return [cls() for cls in _TOOL_CLASSES]


def _has_skoda(hass: HomeAssistant) -> bool:
    """True when a Škoda account is configured — the only brand these tools serve.

    #2872 — the tools and their "This home has a Škoda vehicle" prompt were handed to
    every Assist agent regardless of brand. They drive Škoda-only services, so a home
    with only VW/Audi/SEAT/CUPRA/Porsche accounts got three dead tools and a false
    prompt on every LLM call, and on the auto-"assist" path there was no way to switch
    them off. Gate both registration paths on an actual, non-disabled Škoda entry; a
    mixed fleet that includes a Škoda still gets them.
    """
    return any(
        str(entry.data.get(CONF_BRAND, "")).lower() == "skoda"
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.disabled_by is None
    )


def _selector_serializer() -> Any:
    """HA exposed ``selector_serializer`` publicly in 2026.x; older cores only
    have the private ``_selector_serializer``. Fall back across versions — the
    serializer is an OPTIONAL APIInstance field, so ``None`` is fine too."""
    return getattr(llm, "selector_serializer", None) or getattr(
        llm, "_selector_serializer", None
    )


class VagConnectLLMAPI(llm.API):
    """Custom LLM API (Path B) — selectable under any conversation agent's
    *Control Home Assistant* option. Works on all current HA versions."""

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        # #2872 — only offer the Škoda tools/prompt when a Škoda is actually configured,
        # even though this API is explicitly selected: without one they cannot work and
        # the "This home has a Škoda vehicle" prompt would be false.
        skoda = _has_skoda(self.hass)
        return llm.APIInstance(
            api=self,
            api_prompt=_PROMPT if skoda else "",
            llm_context=llm_context,
            tools=_build_tools() if skoda else [],
            custom_serializer=_selector_serializer(),
        )


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: llm.LLMContext, api_id: str
) -> Any:
    """HA 2026.8+ ``llm`` platform hook (Path A): fold our tools into the default
    "assist" API. Fully guarded so it is inert on any HA build that lacks the
    ``LLMTools`` contract (older cores never call this).

    #2872 — inert too when no Škoda is configured, so a non-Škoda home gets no
    extra tools or prompt folded into its default Assist agent. The brand gate is
    checked before importing ``LLMTools`` so the "no Škoda" case is version-robust."""
    if api_id != llm.LLM_API_ASSIST:
        return None
    if not _has_skoda(hass):
        return None
    try:
        from homeassistant.components.llm import LLMTools  # noqa: PLC0415
    except ImportError:
        return None
    return LLMTools(tools=_build_tools(), prompt=_PROMPT)
