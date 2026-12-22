"""Declarative dashboard settings; Hermes owns the flat JSON panel storage."""

from plugins.memory.config_schema import (
    KIND_JSON, KIND_SELECT, ProviderConfigSchema, ProviderField, ProviderFieldOption,
)

CONFIG_SCHEMA = ProviderConfigSchema(
    name="penny",
    label="Penny",
    fields=(
        ProviderField(
            key="client_id", label="OAuth client id", default="gp5BYA7KMCFWBq9k",
            env_key="PENNY_OAUTH_CLIENT_ID",
            description="Penny for Hermes OAuth client id (public; the default is Penny's). "
                        "Run hermes memory setup to write PENNY_OAUTH_CLIENT_ID to .env.",
        ),
        ProviderField(
            key="capture", label="Capture", kind=KIND_SELECT, default="on", inline=True,
            options=(ProviderFieldOption("on", "On"), ProviderFieldOption("off", "Off")),
            description="With capture on, each turn's messages including tool output go to Penny's cloud. "
                        "Search queries and saved notes also go to Penny's cloud. Data is encrypted at rest "
                        "and read by Penny's background model to write notes.",
        ),
        ProviderField(
            key="tools", label="Tools", kind=KIND_SELECT, default="default", inline=True,
            options=(ProviderFieldOption("default", "Penny's own tools"),
                     ProviderFieldOption("compact", "Compact tools")),
        ),
        ProviderField(
            key="owner_ids", label="Owner ids", kind=KIND_JSON, default="[]",
            description='Only your own direct messages from these platform:user-id pairs are eligible. '
                        'Use ids, never display names, e.g. ["telegram:7654321"]. '
                        'An empty list disables Penny in chat apps.',
        ),
    ),
)
