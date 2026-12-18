"""Live status sensor for the ForgeMind single-button UX.

sensor.forgemind_status mirrors the shared Status object in
hass.data[DOMAIN]['status'] (created in __init__.async_setup before this
platform is discovery-loaded). The sensor registers a listener and writes
state immediately on every status change, so the dashboard flips to
preflight/sending/verifying/final during the long Start sequence instead
of leaving the operator guessing. State/reason/message semantics live in state.py.
v1.4.0 attributes also carry start_available, color (green/amber/red/
grey for the dashboard dot), printer_idle and printer_reason, and the
message/reason are gate-adjusted: when Start is greyed because the
printer is printing/offline or the staged print expired, the message
says so. Gate snapshot changes notify through the same listener.
"""
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import callback

from . import DOMAIN
from .state import Status


async def async_setup_platform(hass, config, async_add_entities, discovery_info=None):
    status = hass.data.setdefault(DOMAIN, {}).setdefault("status", Status())
    async_add_entities([ForgeMindStatusSensor(status)])


class ForgeMindStatusSensor(SensorEntity):
    _attr_has_entity_name = False
    _attr_name = "ForgeMind Status"
    _attr_icon = "mdi:printer-check"
    _attr_unique_id = "forgemind_status"
    _attr_should_poll = False

    def __init__(self, status):
        self._status = status
        self._unregister = None

    @property
    def native_value(self):
        return self._status.state

    @property
    def extra_state_attributes(self):
        return self._status.attributes()

    async def async_added_to_hass(self):
        self._unregister = self._status.register(self._status_changed)

    async def async_will_remove_from_hass(self):
        if self._unregister is not None:
            self._unregister()
            self._unregister = None

    @callback
    def _status_changed(self):
        # Called synchronously from Status.set() on the event loop.
        if self.hass is not None:
            self.async_write_ha_state()
