# Access Manager

Access Manager is an administrator-only Home Assistant add-on for managing people, doors, fingerprint readers, Zigbee/MQTT keypads and their credentials outside Lovelace.

## Highlights

- Links every local identity to a Home Assistant `person.*` entity.
- Manages several fingerprint readers with independent physical ID spaces.
- Registers keypad `code/tag` credentials through physical capture or protected manual entry, independently from the requested keypad action.
- Uses keyed HMAC digests for keypad matching and authenticated encryption for recoverable credential display.
- Offers privacy-by-default temporary reveal and a warned administrator-only mode that keeps credentials visible without storing them as plaintext.
- Requires each door to reference an actionable Home Assistant entity.
- Directly executes the capability-checked door action after authorization.
- Supports a per-door default plus fingerprint/keypad `open`, `unlock`, and `lock` requests.
- Emits one normalized `access_manager_credential` event for automations.
- Provides English and Spanish interfaces.
- Shows the installed app version in the header.
- Creates guided native auto-lock, door-left-open, and denied-access rules with one rule of each type per door.
- Assigns optional door contact sensors and records lock or physical-door opening and closing transitions even when they happen outside Access Manager.
- Uses Home Assistant mobile-app NFC tags as fixed door identifiers, with permissions assigned from each user's credential area.
- Generates release-pinned ESPHome configurations and reports compatible reader firmware versions.
- Sends door-scoped opening, keypad-capture, and denied-code feedback to compatible ESPHome reader displays.
- Exposes `warning`, `info`, and `debug` application log levels in the Home Assistant app configuration; routine HTTP request logging remains disabled.
- Searches up to 10,000 retained activity records, exports filtered results to CSV and asks for confirmation before shortening retention.

Fresh installations start empty. No user, reader, door, entity ID, network address or credential is bundled.

Fingerprint templates remain inside each physical sensor. Access Manager stores identity metadata, reader mappings, protected keypad credential digests, and encrypted recoverable credential values in `/data`.

Full installation, supported-device and configuration documentation is available in the [repository README](https://github.com/kytos22/home-assistant-access-manager#readme).
