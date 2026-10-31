"""Addressed API profiles observed in Bedolaga Bot 5.1.1 (see schema evidence).

These are routes, not a version allowlist. Every operation reads the actual target;
missing endpoints/fields produce diagnosis instead of an invented DB fallback.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    path: str
    auth: str = "web"
    create: str | None = None
    update: str | None = None
    method: str = "PATCH"
    delete: bool = True
    enabled: str | None = "is_active"
    items: str | None = "items"
    identity: str = "id"
    paginated: bool = True
    exact: bool = True
    singleton: bool = False
    query: tuple = ()
    notes: tuple[str, ...] = ()

    @property
    def operations(self):
        return (["resource.create"] if self.create else []) + (["resource.patch"] if self.update else []) + (
            ["resource.delete"] if self.delete else []) + (["resource.set_enabled"] if self.enabled else [])


PROFILES = {
    "tariffs": Profile("/cabinet/admin/tariffs", "cabinet", "TariffCreateRequest", "TariffUpdateRequest",
                       "PUT", items="tariffs", paginated=False, notes=(
        "Squad changes schedule background synchronization of existing subscriptions.",
        "Deletion affects tariff references; a snapshot does not restore subscriptions or external panel effects.")),
    "payment_methods": Profile("/cabinet/admin/payment-methods", "cabinet", update="PaymentMethodConfigUpdateRequest",
        method="PUT", delete=False, enabled="is_enabled", items=None, identity="method_id", paginated=False,
        notes=("Provider configuration, button visibility, webhook reachability and a successful payment are different checks.",)),
    "welcome_texts": Profile("/welcome-texts", create="WelcomeTextCreateRequest", update="WelcomeTextUpdateRequest"),
    "main_menu_messages": Profile("/main-menu/messages", create="UserMessageCreateRequest", update="UserMessageUpdateRequest", exact=False),
    "legacy_buttons": Profile("/main-menu/buttons", create="MainMenuButtonCreateRequest", update="MainMenuButtonUpdateRequest", exact=False,
        notes=("Legacy custom buttons; inspect the active Telegram menu before editing.",)),
    "promo_groups": Profile("/promo-groups", create="PromoGroupCreateRequest", update="PromoGroupUpdateRequest", enabled=None,
        notes=("A default group affects assignment and discount precedence; deletion is not a user-data rollback.",)),
    "promo_codes": Profile("/promo-codes", create="PromoCodeCreateRequest", update="PromoCodeUpdateRequest"),
    "campaigns": Profile("/campaigns", create="CampaignCreateRequest", update="CampaignUpdateRequest", exact=False),
    "offer_templates": Profile("/promo-offers/templates", update="PromoOfferTemplateUpdateRequest", delete=False, paginated=False),
    "info_pages": Profile("/cabinet/admin/info-pages", "cabinet", "InfoPageCreateRequest", "InfoPageUpdateRequest", "PUT",
        items=None, paginated=False, notes=("display_mode and replaces_tab affect existing Bot/Web information surfaces.",)),
    "channels": Profile("/cabinet/admin/channel-subscriptions", "cabinet", "ChannelCreateRequest", "ChannelUpdateRequest",
        exact=False, paginated=False, notes=("Leave rules can disable trial/paid subscriptions; cache invalidation belongs to the upstream route.",)),
    "faq": Profile("/pages/faq", create="FaqPageCreateRequest", update="FaqPageUpdateRequest", method="PUT", paginated=False,
        notes=("Creation may enable FAQ for that language. Language is part of the section address (faq:ru).",)),
    "public_offer": Profile("/pages/public-offer", update="RichTextPageUpdateRequest", method="PUT", delete=False,
        enabled="is_enabled", singleton=True, paginated=False),
    "privacy_policy": Profile("/pages/privacy-policy", update="RichTextPageUpdateRequest", method="PUT", delete=False,
        enabled="is_enabled", singleton=True, paginated=False),
    "service_rules": Profile("/pages/service-rules", update="ServiceRulesUpdateRequest", method="PUT", enabled=None,
        singleton=True, paginated=False),
    "faq_status": Profile("/pages/faq/status", update="FaqStatusUpdateRequest", method="PUT", delete=False,
        enabled="is_enabled", singleton=True, paginated=False),
}

for section, endpoint, schema, method, enabled in (
    ("branding", "", "BrandingNameUpdate", "PUT", None),
    ("theme_colors", "/colors", "ThemeColorsUpdate", "PATCH", None),
    ("themes", "/themes", "EnabledThemesUpdate", "PATCH", None),
    ("animation", "/animation", "AnimationEnabledUpdate", "PATCH", "enabled"),
    ("animation_config", "/animation-config", "AnimationConfigUpdate", "PATCH", "enabled"),
    ("fullscreen", "/fullscreen", "FullscreenEnabledUpdate", "PATCH", "enabled"),
    ("email_auth", "/email-auth", "EmailAuthEnabledUpdate", "PATCH", "enabled"),
    ("analytics", "/analytics", "AnalyticsCountersUpdate", "PATCH", None),
    ("lite_mode", "/lite-mode", "LiteModeEnabledUpdate", "PATCH", "enabled"),
    ("gifts", "/gift-enabled", "GiftEnabledUpdate", "PATCH", "enabled"),
    ("footer", "/footer-enabled", "FooterEnabledUpdate", "PATCH", "enabled"),
):
    PROFILES[section] = Profile("/cabinet/branding" + endpoint, "cabinet", update=schema, method=method,
        delete=False, enabled=enabled, singleton=True, paginated=False,
        notes=("Read-back is API state; frontend rendering and client refresh are separate verification.",))

LANGUAGE_SECTIONS = {"faq", "faq_status", "public_offer", "privacy_policy", "service_rules"}
