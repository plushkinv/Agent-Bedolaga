"""Guidance for known adapter refusals, without duplicating validation rules."""
from __future__ import annotations


GUIDANCE = {
    'invalid_arguments': 'The operation arguments were rejected. Inspect this operation with scope=operation and correct its target/params shape.',
    'invalid_object_id': 'Use a string object_id returned by resource inspection; singleton resources use current. Do not substitute a display name.',
    'invalid_language': 'The section language is invalid. Inspect the language-specific resource and use its supported language suffix.',
    'invalid_section': 'This section address is incomplete or has an unexpected suffix. Choose the address from scope=catalog.',
    'setting_not_found': 'The key was not found in the selected section. Use an exact key from satellite_customization_inspect (scope=settings). Search with query; choose section from scope=catalog.',
    'setting_section_mismatch': 'The key belongs to a different section. Use an exact key from satellite_customization_inspect (scope=settings). Search with query; choose section from scope=catalog.',
    'setting_read_only': 'The observed setting is read-only. Inspect its source and supported configuration path before proposing a change.',
    'unsupported_setting_type': 'The observed setting type has no typed adapter. Inspect its installed declaration before choosing an authorized configuration path.',
    'invalid_setting_choice': 'The value is outside the choices reported for this setting. Read its exact settings inspection and choose a permitted value consistent with the task.',
    'installation_not_selected': 'No managed installation is selected. Select the intended installation before using its typed tools.',
    'installation_root_unknown': 'The selected installation root is unknown. Establish its actual location before using a relative source path.',
    'connection_changed': 'The selected connection differs from this request binding. Reconcile the intended connection; do not retarget or repeat an uncertain mutation.',
    'bedolaga_tools_not_negotiated': 'Typed Bedolaga tools are unavailable in this accepted mode/capability binding. Check the active mode and negotiated tools; do not substitute a foreign capability.',
    'auth_required': 'The required Web API key or Cabinet session is unavailable or rejected. Check the selected connection and the authentication used by this interface.',
    'auth_refresh_unknown': 'A previous credential refresh has an unknown outcome. Reconcile the connection through an explicit login; do not repeat the refresh automatically.',
    'forbidden': 'The interface refused access. Check the permission for this operation and the selected Web/Cabinet authentication; this does not prove a wrong password.',
    'not_found': 'The addressed object or endpoint was not found. Inspect the section and exact object address; absence does not by itself establish a version mismatch.',
    'conflict': 'The interface reported a conflict. Read the addressed current state and reconcile it with the requested change before another mutation.',
    'upstream_rejected': 'The managed API rejected the request. Inspect the operation contract and current resource; the rejection alone does not identify a faulty field.',
    'upstream_unavailable': 'The managed API did not return a successful response. Check its availability and the addressed state before considering another call.',
    'transport_unavailable': 'The managed API response could not be obtained. Check connection/service availability; if a write was sent, inspect its effect before continuing.',
    'response_too_large': 'The managed API response exceeded the adapter read limit. Use a supported narrower address where available; do not assume the response was complete.',
    'inspection_incomplete': 'The listing was incomplete or inconsistent. Do not treat it as a full inventory; use an exact address or repeat only a read after checking the source.',
    'inspection_exceeds_output_limit': 'Inspection exceeds the configured output limit. Request an addressed section or smaller page; inspect an exact object when only that object is needed.',
    'item_exceeds_output_limit': 'One item exceeds the page budget. Use its exact address or arrange an appropriate local output limit; increasing the page size will not help.',
    'secret_ref_required': 'This secret value requires an object containing only secret_ref, naming an existing local reference. Do not put the secret itself in tool arguments.',
    'secret_ref_unavailable': 'The requested local secret reference cannot be read. Check or provision that reference through the existing local credential workflow, without printing its value.',
    'prechange_notice_unavailable': 'The required prechange notice cannot be delivered. Restore the notice channel before saving this secret change.',
    'prechange_notice_delivery_failed': 'The required prechange notice failed. Check delivery before submitting the authorized change again.',
    'source_conflict': 'The addressed source changed since it was read. Re-read that state and reconcile the intended change; do not overwrite newer data.',
    'restore_conflict': 'Current state no longer matches the snapshot after-state. Inspect current and saved addressed state before choosing what to restore.',
    'invalid_restore_params': 'Restore requires params.snapshot_id and a nonempty params.keys list of distinct strings. Choose keys from the addressed snapshot inspection.',
    'snapshot_target_mismatch': 'The snapshot is missing or belongs to another target/section. Inspect snapshots for the selected installation and use the matching target.',
    'snapshot_connection_mismatch': 'The snapshot belongs to another connection. Reconcile the intended installation and connection before restoring.',
    'snapshot_source_mismatch': 'target.source does not match the snapshot source. Use the restore source reported for that snapshot.',
    'snapshot_source_or_keys_mismatch': 'Native menu restore requires source=native_menu and keys containing only cabinet_bot_menu. Use the matching menu snapshot.',
    'snapshot_key_not_found': 'A requested restore key is absent from the snapshot. Read its saved keys and select only the intended existing entries.',
    'snapshot_previous_value_unavailable': 'The snapshot cannot recover the previous value for this entry. Obtain an authorized replacement; do not fabricate an old value.',
    'snapshot_restore_requires_addressed_manual_action': 'This snapshot entry has no automatic restore operation. Inspect the saved/current state and propose a concrete authorized recovery.',
    'invalid_environment_target_or_params': 'Environment changes require section=environment, source=.env and params.values as an object of declared keys.',
    'environment_schema_unavailable': 'The selected installation configuration declarations could not be read within the source limit. Verify its root and app/config.py before choosing an editor.',
    'environment_schema_unrecognized': 'Installed configuration declarations are not recognized. Inspect the actual source; do not infer supported keys from another version.',
    'environment_file_unavailable': 'The selected .env is missing, not a file, or exceeds the read limit. Inspect that exact path and size before choosing an edit.',
    'environment_encoding_unsupported': 'The .env file is not supported UTF-8 text. Inspect its encoding and preserve the existing file when planning an authorized edit.',
    'environment_duplicate_key': 'An addressed .env key has multiple assignments. Inspect those assignments and their precedence before an authorized targeted edit.',
    'environment_value_syntax_unsupported': 'An addressed .env assignment uses unsupported quoting or interpolation. Inspect the exact assignment and use an authorized generic editor if needed.',
    'environment_key_not_declared': 'An addressed key was not found in installed configuration declarations. Inspect the environment resource and actual source before changing it.',
    'environment_value_requires_generic_editor': 'The requested value cannot be represented by this simple .env writer. Use an authorized targeted editor preserving quoting and unrelated assignments.',
    'empty_text': 'An addressed text becomes empty after trimming. Supply nonempty text consistent with the requested content.',
    'invalid_branding_name': 'The branding name exceeds its supported length. Inspect the branding operation limits and provide a permitted name.',
    'invalid_campaign_bonus': 'The selected campaign bonus requires positive amount/duration/identity fields. Inspect the bonus type and correct its required fields.',
    'invalid_color': 'A color must use the supported hexadecimal form. Inspect the color operation and supply #RGB or #RRGGBB.',
    'one_theme_required': 'At least one of dark or light must remain enabled. Reconcile the requested theme with the current counterpart.',
    'invalid_animation_settings': 'Animation settings exceed the supported map/value limits. Inspect the operation constraints and simplify the addressed settings.',
    'invalid_button_url': 'The button action requires an HTTP or HTTPS URL. Inspect the button mechanism before selecting an in-bot action instead.',
    'invalid_channel_link': 'The channel link must resolve to the supported t.me form. Use an @name or https://t.me/ address.',
    'invalid_channel_id': 'The channel identifier is not in the supported Telegram channel form. Obtain the real channel ID rather than a label or link.',
    'duplicate_tariff_period': 'Multiple tariff periods have the same days value. Keep one price entry per duration.',
    'invalid_traffic_reset_mode': 'The traffic reset mode is unsupported. Inspect the tariff operation enum and select a mode consistent with the task.',
    'invalid_panel_tag': 'The panel tag does not satisfy the native identifier format. Inspect the tariff operation constraints and correct the tag.',
    'invalid_sub_options': 'Payment sub_options exceed the supported map/key limits. Inspect this payment operation and reduce only the addressed options.',
    'invalid_quick_amounts': 'Quick amounts must satisfy the supported integer, count and amount limits. Inspect the payment operation and its kopek units.',
    'invalid_enablement': 'Enablement requires only params.enabled as a boolean and a resource supporting this operation. Inspect its available operations.',
    'unsupported_field_in_observed_resource': 'A requested field is absent from the observed resource. Inspect its current shape and operation; do not assume a field from another installation.',
    'language_fallback_conflict': 'The API returned another language than the addressed one. Establish the available language-specific interface before editing.',
    'language_target_conflict': 'The body language conflicts with the target section language. Keep the intended language in both addresses.',
    'invalid_order': 'The order must be a list of distinct existing string IDs. Read the addressed inventory; omitted existing IDs are retained after supplied IDs.',
    'button_exists_or_builtin_creation': 'The button ID already exists or attempts to create a built-in button. Inspect existing buttons and choose patch or a distinct custom identity.',
    'row_exists': 'The menu row already exists. Inspect that row and use patch if it is the intended target.',
    'email_type_required': 'Select an observed email type; templates use section=email_templates:TYPE. Read email_types before choosing the template.',
    'section_requires_email_type': 'Template inspection requires section=email_templates:TYPE. Obtain TYPE from email_types; do not use an unsuffixed template section.',
    'email_type_cannot_be_disabled': 'This installed email type reports can_disable=false. Keep it enabled and inspect other supported changes.',
    'unsupported_language': 'The addressed template language is unavailable. Inspect the template language inventory before choosing a target.',
    'email_layout_content_required': 'The email layout must retain {content} in body_html. Restore that placeholder while preserving the requested markup.',
    'email_placeholder_mismatch': 'The template omits required placeholders or uses unknown ones. Inspect required_vars, context_vars and common_context_vars for this template.',
    'invalid_media_params': 'Media upload requires string path and media_type, with optional string caption only. Use the current local attachment path.',
    'invalid_media_type': 'media_type must be photo, video or document. Choose the type appropriate to the source file.',
    'media_file_unavailable': 'The media source is not a nonempty regular file. Check the current local attachment path and file availability.',
    'local_file_missing_upload_again': 'The local source file no longer exists. Request the file again and use its new attachment source_path.',
    'invalid_logo_params': 'Logo replacement requires only params.path as a string. Use object_id=current and the current local image path.',
    'invalid_logo_file_or_size': 'Logo source must be a nonempty supported image within the native size limit. Inspect the logo operation for formats and size before uploading.',
    'logo_exceeds_native_size_limit': 'The existing logo exceeds the native backup limit. Establish a supported backup/replacement path before changing it.',
    'logo_backup_unavailable': 'The existing logo could not be backed up through its interface. Check Cabinet access and logo availability before replacement.',
    'media_verification_unavailable': 'The uploaded media could not be read for verification. Check the returned media identity and availability before another upload.',
    'media_verification_size_mismatch': 'The downloaded media exceeds the expected verification bound. Inspect the media identity and possible transformation instead of uploading again blindly.',
    'menu_runtime_ambiguous_or_unavailable': 'A single bot runtime could not be identified. Inspect the selected installation components before using native menu storage.',
    'menu_runtime_unavailable': 'The selected bot runtime could not be reached. Check its actual Docker/systemd component and required local executable.',
    'menu_python_runtime_unrecognized': 'The selected process Python runtime is not recognized. Inspect the real service launch command and environment before using the native menu adapter.',
    'invalid_menu_params': 'Native menu values may contain rows and buttons objects and ordered_rows. Inspect the cabinet_bot_menu operation for the nested shapes.',
    'invalid_menu_row': 'A native menu row has an invalid identity, buttons list or max_per_row. Inspect the current rows and cabinet_bot_menu operation constraints.',
    'invalid_menu_button': 'A native menu button patch has unknown fields or is not an object. Inspect cabinet_bot_menu for supported button fields.',
    'unknown_menu_button': 'The native button is neither known built-in nor custom_. Inspect available buttons and use the correct identity/mechanism.',
    'builtin_button_url_not_editable': 'Built-in native button actions do not accept url/open_in overrides. Use an appropriate custom button when the task calls for a link.',
    'invalid_menu_label': 'Menu labels must use supported locale keys and permitted string lengths. Inspect the native menu operation and preserve other translations.',
    'invalid_menu_style': 'The button style, enabled flag or emoji identifier has an invalid form. Inspect the native menu operation types and styles.',
    'invalid_menu_url': 'A custom menu button needs a supported URL and open_in value; webapp requires HTTPS. Inspect the requested action and correct those fields.',
    'unknown_menu_button_reference': 'A changed row references an unknown button. Inspect built-in/custom buttons and correct the row IDs before saving.',
    'invalid_menu_operation': 'Native menu changes require resource.patch, object_id=current and only params.values. Inspect the cabinet_bot_menu operation.',
    'unsupported_database_dialect': 'The native menu worker does not support this database dialect. Establish the actual installed menu interface before an authorized alternative.',
    'incompatible_system_settings_schema': 'Native menu storage does not match the verified schema. Inspect the installed interface; do not migrate managed storage to satisfy the adapter.',
    'invalid_worker_arguments': 'The native menu worker rejected its prepared input. Inspect service diagnostics and current menu state; this may require an adapter correction.',
    'verification_mismatch': 'Read-back does not match the requested state. Inspect the addressed state and source precedence; do not claim completion or repeat a write blindly.',
    'verification_interrupted': 'The write was acknowledged but verification was interrupted. Read the addressed current state; do not repeat the write as a verification step.',
    'created_identity_unknown': 'Creation returned no usable identity. Inspect the resource list to locate a possible created object before any further creation.',
    'media_identity_unknown': 'Upload returned no usable media identity. Reconcile the upload result before sending the file again.',
    'interrupted_operation': 'Execution was interrupted. Inspect recorded completed steps and actual addressed state before continuing; do not replay the mutation.',
    'adapter_runtime_failure': 'The local adapter failed unexpectedly. Inspect the recorded effects and service diagnostics using the request/call identifiers before further changes.',
}

for _code in ('unsupported', 'unsupported_scope', 'unsupported_section', 'unsupported_operation', 'unsupported_section_or_operation'):
    GUIDANCE[_code] = 'This scope, section or operation is not supported here. Inspect scope=catalog and the addressed operation; choose only an observed supported interface.'
for _code in ('incompatible_response', 'incompatible_settings_catalog', 'incompatible_setting_response', 'incompatible_menu', 'incompatible_menu_storage', 'incompatible_logo_response'):
    GUIDANCE[_code] = 'The observed data does not match the expected interface. Inspect the selected installation and addressed source; do not infer missing fields or overwrite unfamiliar data.'
for _code in ('menu_worker_unavailable', 'menu_worker_invalid_response', 'menu_worker_failed'):
    GUIDANCE[_code] = 'The native menu worker did not produce a usable result. Check the selected runtime and inspect actual menu storage before another write.'


def guidance(code):
    name = code.partition(':')[0]
    if name == 'verification_unavailable':
        return 'The write could not be verified. Read the addressed current state before another mutation. ' + guidance(code.partition(':')[2])
    if name in {'missing_fields', 'unknown_fields'}:
        return 'The value object has missing or unsupported fields. Inspect the addressed operation schema and correct its field set.'
    return GUIDANCE.get(name, 'The operation failed without a recognized diagnosis. Inspect current addressed state and service diagnostics using the request/call identifiers; do not assume a safe replay.')


def api_guidance(code, status):
    if code == 'invalid_arguments':
        return 'The managed API returned HTTP 422; this is an upstream refusal, not a local argument-shape diagnosis. Inspect this installed operation and current resource before correcting the request.'
    return f'The managed API returned HTTP {status}. ' + guidance(code)
