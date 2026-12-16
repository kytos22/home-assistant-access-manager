# Project TODO

## Integration coverage

- [ ] Exercise simultaneous activity from two physical fingerprint readers assigned to independent doors.
- [ ] Verify recovery from a Supervisor archive on a dedicated test installation.
- [ ] Exercise administrator session expiry and recovery with Device Builder and the mobile panel.

## Reliability and compatibility

- [x] Improve the panel locally: compact responsive layout, searchable/paged people, recent-event filters, mobile credential expansion, stable menus during polling, clear connection status, keyboard tabs, and dialog focus management.
- [x] Correct free fingerprint-slot selection and preserve a valid user-selected slot during polling. Re-enable enrollment controls after mutations.
- [x] Harden backend inputs and persistence: reject malformed/scalar JSON, invalid numeric path IDs, and non-boolean flags; create a linked Person atomically; require a confirmed Person link when adding new physical credentials.
- [x] Guard firmware submissions across pending/running operations for the same configuration; deduplicate followers and bound Home Assistant request/response waits.
- [ ] Make Supervisor-managed hot backups SQLite/WAL-consistent, including the credential encryption material. A separately tested manual data snapshot tool now exists; this does not prove the current `backup: hot` archive/restore path is consistent or register the custom bundle as a Supervisor backup.
- [x] Make legacy ESPHome Dashboard `firmware/follow_job` observational and idempotent. Explicit submissions start one cached operation; repeated/concurrent followers observe it. Cancelling an observer does not cancel its process. Lost jobs after restart fail with a manual-review message rather than spawning again. Tested with simulated sockets; a real OTA remains a separate validation step.
- [x] Normalize the newer Device Builder nested `runtime_state.state` response alongside legacy flat responses, without exporting private runtime fields.
- [x] Support current English and original Spanish firmware entity names during device-scoped legacy discovery; reject invalid nested reader configuration and preserve failed process status in legacy job listings.
- [x] Add reproducible browser checks and a dedicated CI job; derive CI image build metadata from the app manifest instead of the stale `0.14.0` value.
- [ ] Refresh the CI compatibility matrix and dependency checks for supported Home Assistant, Python, ESPHome, and Device Builder versions. Firmware compilation CI still pins ESPHome `2026.7.0`; current review does not claim a newer physical firmware build.
- [ ] Gradually split authorization, person/credential storage, and Device Builder transport out of the large application module, preserving the tested behavior.
- [ ] Add a per-reader operation queue to coordinate enrollment/deletion with explicit progress, cancellation, and recovery semantics for sensors that can perform only one physical operation at a time.
- [x] Add backend pagination, full retained-history filters, CSV export and retention confirmation. Check retention changes on synthetic data and verify pagination and CSV against the temporary copy of the real registry.
- [ ] Complete API schemas and localized structured errors.

## Reader update notifications

- [ ] Separate reader firmware update notices from ESPHome framework updates.
  - Updating ESPHome repeatedly produces an update notice for a managed reader even when its Access Manager firmware release has not changed.
  - Keep the reader's own firmware version and update status separate from the ESPHome version used to build it.
  - Provide a documented, optional way to suppress the Home Assistant ESPHome-generated update entity for managed readers, without disabling their firmware-version sensors or unrelated devices' updates.
  - Preserve manual compilation and OTA through Access Manager and ESPHome Device Builder, and keep reader-release notices available in Access Manager.
  - Make the setup repeatable across installations; do not hardcode a particular reader entity ID or silently change Home Assistant configuration.
  - Explain that suppressing the generic entity also hides ESPHome maintenance/security update notices for that reader; these updates still require periodic review.
  - Verify that an ESPHome-only version change does not produce a reader-release notice, while a newer supported reader firmware release still does.
