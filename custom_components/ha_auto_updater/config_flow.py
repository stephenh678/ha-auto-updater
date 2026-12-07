"""Config flow and options flow for HA Auto Updater."""
from __future__ import annotations

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TimeSelector,
)

from .const import (
    BLOCKING_ENTITY_DOMAINS,
    CONF_ABORT_ON_BACKUP_FAILURE,
    CONF_BACKUP_KEEP_DAYS,
    CONF_BLOCKING_ENTITIES,
    CONF_DAY_OF_WEEK,
    CONF_ENABLED,
    CONF_EXCLUDED_ENTITIES,
    CONF_FREQUENCY,
    CONF_INCLUDE_MAJOR,
    CONF_MAX_UPDATES_PER_RUN,
    CONF_MIN_DISK_SPACE_GB,
    CONF_MIN_RELEASE_AGE_DAYS,
    CONF_NOTIFY_ON_NEW_UPDATES,
    CONF_NOTIFY_SERVICE,
    CONF_PRE_NOTIFY_DELAY,
    CONF_QUIET_END,
    CONF_QUIET_START,
    CONF_RETRY_DELAY,
    CONF_STAGGER_DELAY,
    CONF_TIME_OF_DAY,
    CONF_WEEKLY_DIGEST,
    DATA_COORDINATOR,
    DAYS_OF_WEEK,
    DEFAULT_ABORT_ON_BACKUP_FAILURE,
    DEFAULT_BACKUP_KEEP_DAYS,
    DEFAULT_BLOCKING_ENTITIES,
    DEFAULT_DAY_OF_WEEK,
    DEFAULT_ENABLED,
    DEFAULT_FREQUENCY,
    DEFAULT_INCLUDE_MAJOR,
    DEFAULT_MAX_UPDATES_PER_RUN,
    DEFAULT_MIN_DISK_SPACE_GB,
    DEFAULT_MIN_RELEASE_AGE_DAYS,
    DEFAULT_NOTIFY_ON_NEW_UPDATES,
    DEFAULT_NOTIFY_SERVICE,
    DEFAULT_PRE_NOTIFY_DELAY,
    DEFAULT_RETRY_DELAY,
    DEFAULT_STAGGER_DELAY,
    DEFAULT_TIME_OF_DAY,
    DEFAULT_WEEKLY_DIGEST,
    DOMAIN,
    FREQUENCY_OPTIONS,
    MAX_RELEASE_AGE_DAYS,
)
from .settings import SETTING_DEFAULTS
from .util import entity_title


def _update_entity_map(hass) -> dict:
    """Update entities offered for exclusion, labelled with their title when they have one."""
    return {
        e.entity_id: entity_title(e)
        for e in hass.states.async_all("update")
    }


def _build_schema(options: dict, update_entity_map: dict) -> vol.Schema:
    # An excluded entity that no longer exists must stay selectable: multi_select
    # rejects ids outside its options, so the saved list could never be submitted.
    update_entity_map = {
        **{
            eid: eid
            for eid in options.get(CONF_EXCLUDED_ENTITIES, [])
            if eid not in update_entity_map
        },
        **update_entity_map,
    }
    return vol.Schema(
        {
            vol.Required(
                CONF_ENABLED,
                default=options.get(CONF_ENABLED, DEFAULT_ENABLED),
            ): bool,
            vol.Required(
                CONF_FREQUENCY,
                default=options.get(CONF_FREQUENCY, DEFAULT_FREQUENCY),
            ): vol.In(FREQUENCY_OPTIONS),
            vol.Required(
                CONF_TIME_OF_DAY,
                default=options.get(CONF_TIME_OF_DAY, DEFAULT_TIME_OF_DAY),
            ): TimeSelector(),
            vol.Optional(
                CONF_DAY_OF_WEEK,
                default=options.get(CONF_DAY_OF_WEEK, DEFAULT_DAY_OF_WEEK),
            ): vol.In(list(DAYS_OF_WEEK.keys())),
            vol.Required(
                CONF_ABORT_ON_BACKUP_FAILURE,
                default=options.get(CONF_ABORT_ON_BACKUP_FAILURE, DEFAULT_ABORT_ON_BACKUP_FAILURE),
            ): bool,
            vol.Required(
                CONF_PRE_NOTIFY_DELAY,
                default=options.get(CONF_PRE_NOTIFY_DELAY, DEFAULT_PRE_NOTIFY_DELAY),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=60, step=1,
                    unit_of_measurement="min",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_STAGGER_DELAY,
                default=options.get(CONF_STAGGER_DELAY, DEFAULT_STAGGER_DELAY),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=300, step=1,
                    unit_of_measurement="sec",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_RETRY_DELAY,
                default=options.get(CONF_RETRY_DELAY, DEFAULT_RETRY_DELAY),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=300, step=10,
                    unit_of_measurement="sec",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_INCLUDE_MAJOR,
                default=options.get(CONF_INCLUDE_MAJOR, DEFAULT_INCLUDE_MAJOR),
            ): bool,
            vol.Required(
                CONF_MIN_RELEASE_AGE_DAYS,
                default=options.get(CONF_MIN_RELEASE_AGE_DAYS, DEFAULT_MIN_RELEASE_AGE_DAYS),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=MAX_RELEASE_AGE_DAYS, step=1,
                    unit_of_measurement="days",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MAX_UPDATES_PER_RUN,
                default=options.get(CONF_MAX_UPDATES_PER_RUN, DEFAULT_MAX_UPDATES_PER_RUN),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0, max=50, step=1,
                    unit_of_measurement="updates",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_MIN_DISK_SPACE_GB,
                default=options.get(CONF_MIN_DISK_SPACE_GB, DEFAULT_MIN_DISK_SPACE_GB),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=0.5, max=20.0, step=0.5,
                    unit_of_measurement="GB",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(
                CONF_BACKUP_KEEP_DAYS,
                default=options.get(CONF_BACKUP_KEEP_DAYS, DEFAULT_BACKUP_KEEP_DAYS),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=1, max=90, step=1,
                    unit_of_measurement="days",
                    mode=NumberSelectorMode.BOX,
                )
            ),
            # suggested_value so a cleared time really clears (empty = quiet hours off)
            vol.Optional(
                CONF_QUIET_START,
                description={"suggested_value": options.get(CONF_QUIET_START) or None},
            ): TimeSelector(),
            vol.Optional(
                CONF_QUIET_END,
                description={"suggested_value": options.get(CONF_QUIET_END) or None},
            ): TimeSelector(),
            vol.Optional(
                CONF_NOTIFY_SERVICE,
                default=options.get(CONF_NOTIFY_SERVICE, DEFAULT_NOTIFY_SERVICE),
            ): str,
            vol.Required(
                CONF_WEEKLY_DIGEST,
                default=options.get(CONF_WEEKLY_DIGEST, DEFAULT_WEEKLY_DIGEST),
            ): bool,
            vol.Required(
                CONF_NOTIFY_ON_NEW_UPDATES,
                default=options.get(CONF_NOTIFY_ON_NEW_UPDATES, DEFAULT_NOTIFY_ON_NEW_UPDATES),
            ): bool,
            vol.Optional(
                CONF_EXCLUDED_ENTITIES,
                default=options.get(CONF_EXCLUDED_ENTITIES, []),
            ): cv.multi_select(update_entity_map),
            # suggested_value rather than default, so clearing every entity
            # actually clears the list instead of restoring the old selection.
            vol.Optional(
                CONF_BLOCKING_ENTITIES,
                description={
                    "suggested_value": options.get(CONF_BLOCKING_ENTITIES, DEFAULT_BLOCKING_ENTITIES)
                },
            ): EntitySelector(
                EntitySelectorConfig(domain=BLOCKING_ENTITY_DOMAINS, multiple=True)
            ),
        }
    )


class AutoUpdaterConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle the initial setup UI."""

    VERSION = 2

    async def async_step_user(self, user_input: dict | None = None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")

        if user_input is not None:
            return self.async_create_entry(title="HA Auto Updater", data=user_input)

        return self.async_show_form(
            step_id="user",
            data_schema=_build_schema({}, _update_entity_map(self.hass)),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry):
        return AutoUpdaterOptionsFlow()


class AutoUpdaterOptionsFlow(config_entries.OptionsFlow):
    """Handle the settings / configure UI."""

    async def async_step_init(self, user_input: dict | None = None):
        current = {**self.config_entry.data, **self.config_entry.options}

        if user_input is not None:
            # An emptied entity selector is left out of the submitted form.
            user_input = {CONF_BLOCKING_ENTITIES: [], CONF_QUIET_START: "", CONF_QUIET_END: "", **user_input}
            merged = {**current, **user_input}

            # Write the settings file, which is what the integration reads.
            # The entry's options are written too, by async_create_entry below:
            # they are the lower layer, and keeping them current is what makes
            # a rollback to 1.5.2 land on the user's latest configuration
            # rather than whatever they had before migrating.
            coordinator = (
                self.hass.data.get(DOMAIN, {})
                .get(self.config_entry.entry_id, {})
                .get(DATA_COORDINATOR)
            )
            if coordinator is not None:
                known = {k: v for k, v in merged.items() if k in SETTING_DEFAULTS}
                await coordinator.async_set_settings(known)
                # The update listener used to re-arm the timer from its own
                # task; now the flow awaits it in order.
                await coordinator.async_apply_schedule_change()

            return self.async_create_entry(title="", data=merged)

        return self.async_show_form(
            step_id="init",
            data_schema=_build_schema(current, _update_entity_map(self.hass)),
        )
