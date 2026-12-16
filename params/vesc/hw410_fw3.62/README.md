# Reference VESC Firmware & Configuration (`hw=410`, FW `3.62`)

Pinned reference binaries and XML exports used by `scripts/vesc_provision.py` to
bring UT-AV cars with VESC hardware `410` (or `411`/`412`) up to firmware and
configuration parity.

## Provenance

- **`VESC_servoout.bin`**: Copied from `ut-amrl/vesc_tool` (`fw_v3.62_amrl` branch),
  `res/firmwares/410_o_411_o_412/VESC_servoout.bin` (`393208` bytes). The
  `servoout` build enables `COMM_SET_SERVO_POS` on the PPM pin for steering.
- **`mcconf.bin` / `mcconf.xml`**: Captured from working parity car `utav02`
  (verified byte-for-byte identical to live `utav12`), `403` bytes,
  layout signature `0x1dffe636` (3S LiPo cutoff `10.0 V` / `8.0 V`,
  `±60 A` motor, `±100000 ERPM`).
- **`appconf.bin` / `appconf.xml`**: Captured from `utav02` (`331` bytes,
  layout signature `0x2eac42b0`, `APP_UART` / `115200` baud). Only byte `4`
  (`controller_id`) varies across cars (`utav02`: `93`, `utav12`: `113`);
  `scripts/vesc_provision.py` sets `controller_id` from the car number or
  `--controller-id`.

## Checksums (SHA-256)

| File | Size (B) | SHA-256 |
| --- | ---: | --- |
| `VESC_servoout.bin` | 393208 | `219f765bbe0da9edb2d6c01aa9c2e538e9965ccd5d7898ca9a4248723d82845a` |
| `mcconf.bin` | 403 | `ff7bceea3fbe4e1b15f520cdd1d28ae6aefc627731b957234bcd937128b21d73` |
| `appconf.bin` | 331 | `ea81bf26eeaf3a51816bb32f285c3e3b367cd3bcae76d0d0f35ef17f7cadc883` |
| `mcconf.xml` | 6320 | `db6e6abf40250183731992039ed3cd98d34595b07dfb2b07df4bbb445718c56d` |
| `appconf.xml` | 7082 | `b0ece8bc2f445d12429c2f2fc331ec9bffceaa8b9969f9ad40cd0969c192c567` |
