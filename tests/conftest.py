"""Small Home Assistant stubs for unit-testing the integration in isolation."""

from datetime import UTC, datetime
import json
from pathlib import Path
import sys
import types

_TRANSLATIONS = json.loads(
    (
        Path(__file__).parent.parent
        / "custom_components/mycloud/translations/en.json"
    ).read_text(encoding="utf-8")
)

homeassistant = types.ModuleType("homeassistant")
components = types.ModuleType("homeassistant.components")
sensor = types.ModuleType("homeassistant.components.sensor")
config_entries = types.ModuleType("homeassistant.config_entries")
const = types.ModuleType("homeassistant.const")
core = types.ModuleType("homeassistant.core")
helpers = types.ModuleType("homeassistant.helpers")
entity = types.ModuleType("homeassistant.helpers.entity")
storage = types.ModuleType("homeassistant.helpers.storage")
selector = types.ModuleType("homeassistant.helpers.selector")
update_coordinator = types.ModuleType("homeassistant.helpers.update_coordinator")
device_registry = types.ModuleType("homeassistant.helpers.device_registry")
entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")
entity_registry = types.ModuleType("homeassistant.helpers.entity_registry")
issue_registry = types.ModuleType("homeassistant.helpers.issue_registry")
util = types.ModuleType("homeassistant.util")
dt_util = types.ModuleType("homeassistant.util.dt")
exceptions = types.ModuleType("homeassistant.exceptions")


class ConfigEntry:
    pass


class ConfigFlow:
    def __init_subclass__(cls, domain=None, **kwargs):
        return super().__init_subclass__(**kwargs)

    def async_create_entry(self, **kwargs):
        return kwargs

    def async_show_form(self, **kwargs):
        return kwargs


class OptionsFlow(ConfigFlow):
    pass


class HomeAssistant:
    pass


class HomeAssistantError(Exception):
    """Resolves translated messages like the real class does."""

    def __init__(
        self,
        *args,
        translation_domain=None,
        translation_key=None,
        translation_placeholders=None,
    ):
        super().__init__(*args)
        self.translation_key = translation_key
        self._message = (
            _TRANSLATIONS["exceptions"][translation_key]["message"].format(
                **(translation_placeholders or {})
            )
            if translation_key
            else None
        )

    def __str__(self):
        return self._message or super().__str__()


class UpdateFailed(HomeAssistantError):
    pass


class UpdateFailedUnreachable(UpdateFailed):
    pass


class ConfigEntryAuthFailed(HomeAssistantError):
    pass


class CoordinatorEntity:
    @classmethod
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, coordinator, context=None):
        self.coordinator = coordinator

    @property
    def available(self):
        return self.coordinator.last_update_success


class DataUpdateCoordinator:
    @classmethod
    def __class_getitem__(cls, item):
        return cls

    def __init__(self, hass, logger, **kwargs):
        self.hass = hass
        self.data = None
        self.config_entry = kwargs.get("config_entry")
        self.last_exception = None
        self.update_method = kwargs.get("update_method")
        self.update_interval = kwargs.get("update_interval")
        self.last_update_success = True
        self.updated_data_calls = 0
        self.update_error_calls = 0
        self._listeners = []

    async def async_config_entry_first_refresh(self):
        self.data = await self.update_method()

    async def async_shutdown(self):
        pass

    def async_set_updated_data(self, data):
        self.data = data
        self.last_update_success = True
        self.updated_data_calls += 1
        for listener in tuple(self._listeners):
            listener()

    def async_set_update_error(self, error):
        self.last_update_success = False
        self.update_error_calls += 1

    def async_update_listeners(self):
        for listener in tuple(self._listeners):
            listener()

    def async_add_listener(self, update_callback, context=None):
        self._listeners.append(update_callback)

        def remove_listener():
            if update_callback in self._listeners:
                self._listeners.remove(update_callback)

        return remove_listener


config_entries.ConfigEntry = ConfigEntry
config_entries.ConfigFlowResult = dict
config_entries.ConfigFlow = ConfigFlow
config_entries.OptionsFlow = OptionsFlow
core.HomeAssistant = HomeAssistant
core.callback = lambda func: func
sensor.SensorEntity = type("SensorEntity", (), {})
sensor.SensorStateClass = types.SimpleNamespace(MEASUREMENT="measurement")
sensor.SensorDeviceClass = types.SimpleNamespace(
    DATA_SIZE="data_size", ENUM="enum", TEMPERATURE="temperature"
)
const.UnitOfTemperature = types.SimpleNamespace(CELSIUS="°C")
const.EntityCategory = types.SimpleNamespace(DIAGNOSTIC="diagnostic")
const.Platform = types.SimpleNamespace(SENSOR="sensor")
device_registry.DeviceInfo = lambda **kwargs: kwargs
device_registry.async_get = lambda hass: None
device_registry.AnyDeviceEntry = object
device_registry.DeviceEntry = object
entity_registry.async_get = lambda hass: None
issue_registry.IssueSeverity = types.SimpleNamespace(WARNING="warning")
issue_registry.async_create_issue = lambda *args, **kwargs: None
issue_registry.async_delete_issue = lambda *args, **kwargs: None
dt_util.utcnow = lambda: datetime.now(UTC)
const.MATCH_ALL = "*"
const.PERCENTAGE = "%"
const.STATE_ON = "on"
const.STATE_OFF = "off"
entity_platform.AddConfigEntryEntitiesCallback = object
exceptions.HomeAssistantError = HomeAssistantError
exceptions.ConfigEntryAuthFailed = ConfigEntryAuthFailed
const.UnitOfInformation = types.SimpleNamespace(BYTES="B", TERABYTES="TB")
entity.DeviceInfo = lambda **kwargs: kwargs
entity.EntityCategory = types.SimpleNamespace(DIAGNOSTIC="diagnostic")


class Store:
    @classmethod
    def __class_getitem__(cls, item):
        return cls


storage.Store = Store
selector.TextSelector = lambda config=None: str
selector.TextSelectorConfig = lambda **kwargs: kwargs
selector.TextSelectorType = types.SimpleNamespace(PASSWORD="password")
update_coordinator.CoordinatorEntity = CoordinatorEntity
update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
update_coordinator.UpdateFailed = UpdateFailed
update_coordinator.UpdateFailedUnreachable = UpdateFailedUnreachable

homeassistant.components = components
homeassistant.config_entries = config_entries
homeassistant.const = const
homeassistant.core = core
homeassistant.helpers = helpers
homeassistant.exceptions = exceptions
helpers.device_registry = device_registry
helpers.entity_platform = entity_platform
helpers.entity_registry = entity_registry
helpers.issue_registry = issue_registry
homeassistant.util = util
util.dt = dt_util
components.sensor = sensor
helpers.entity = entity
helpers.selector = selector
helpers.storage = storage
helpers.update_coordinator = update_coordinator

sys.modules.setdefault("homeassistant", homeassistant)
sys.modules.setdefault("homeassistant.components", components)
sys.modules.setdefault("homeassistant.components.sensor", sensor)
sys.modules.setdefault("homeassistant.config_entries", config_entries)
sys.modules.setdefault("homeassistant.const", const)
sys.modules.setdefault("homeassistant.core", core)
sys.modules.setdefault("homeassistant.helpers", helpers)
sys.modules.setdefault("homeassistant.helpers.entity", entity)
sys.modules.setdefault("homeassistant.helpers.selector", selector)
sys.modules.setdefault("homeassistant.helpers.entity_registry", entity_registry)
sys.modules.setdefault("homeassistant.helpers.issue_registry", issue_registry)
sys.modules.setdefault("homeassistant.util", util)
sys.modules.setdefault("homeassistant.util.dt", dt_util)
sys.modules.setdefault("homeassistant.helpers.storage", storage)
sys.modules.setdefault("homeassistant.helpers.update_coordinator", update_coordinator)
sys.modules.setdefault("homeassistant.helpers.device_registry", device_registry)
sys.modules.setdefault("homeassistant.helpers.entity_platform", entity_platform)
sys.modules.setdefault("homeassistant.exceptions", exceptions)
