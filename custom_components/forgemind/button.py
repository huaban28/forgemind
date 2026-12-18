"""Single dashboard button for the ForgeMind approval gate.

One press of 'Start print (bed clear)' (the dashboard card label; entity
button.forgemind_start_print) is the administrator's bed-clear/START
attestation, exactly as the old Confirm Print press was. Preflight,
version pin, claim, the single send and verification all run inside that
one press, under one lock, with live feedback on
sensor.forgemind_status. The press must come from a direct
administrator user context (checked in __init__.start_print).

v1.4.0: the button is greyed (available=False) unless a staged print is
ready AND the printer is idle -- unavailable while printing, sending,
verifying or in preflight, with no/expired staged print, and in every
blocked/final state. Availability is a pure read of the shared Status
gate snapshot (state.gate_info); __init__ keeps that snapshot live via
the Anycubic coordinator listener, printer entity state changes and
the 15 s tick, and this entity re-writes on every Status change, so the
dashboard greys/un-greys without a press. The status sensor's message
explains why. Greyed is presentation only: a press that somehow still
arrives runs the full safety sequence and is refused distinctly.
"""
from homeassistant.components.button import ButtonEntity
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError

from . import DOMAIN
from .state import Status,gate_info


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    status = hass.data.setdefault(DOMAIN, {}).setdefault("status", Status())
    async_add_entities([ForgeMindStartButton(hass, status)])


class ForgeMindStartButton(ButtonEntity):
    _attr_has_entity_name = False
    _attr_name = "ForgeMind Start Print"
    _attr_icon = "mdi:printer"
    _attr_unique_id = "forgemind_start_print"
    _attr_should_poll = False

    def __init__(self, hass, status=None):
        self.hass = hass
        if status is None:
            status = hass.data.setdefault(DOMAIN, {}).setdefault("status", Status())
        self._status = status
        self._unregister = None

    @property
    def available(self):
        return gate_info(self._status)["available"]

    @property
    def extra_state_attributes(self):
        gate = gate_info(self._status)
        return dict(start_available=gate["available"], color=gate["color"],
                    message=gate["message"], reason=gate["reason"],
                    printer_idle=gate["printer_idle"],
                    printer_reason=gate["printer_reason"])

    async def async_added_to_hass(self):
        self._unregister = self._status.register(self._status_changed)

    async def async_will_remove_from_hass(self):
        if self._unregister is not None:
            self._unregister()
            self._unregister = None

    @callback
    def _status_changed(self):
        # Called synchronously from Status.set()/gate refresh on the
        # event loop; only write once HA has added the entity.
        if self.hass is not None and getattr(self, "entity_id", None):
            self.async_write_ha_state()

    async def async_press(self):
        # Capture the call context synchronously; HA sets it immediately
        # before invoking async_press (helpers/service.py _with_context).
        context = getattr(self, "_context", None)
        if not context or not context.user_id:
            raise HomeAssistantError("Direct administrator confirmation required")
        await self.hass.data[DOMAIN]["start_print"](context)
