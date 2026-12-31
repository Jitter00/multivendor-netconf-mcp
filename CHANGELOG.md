# Changelog

## [0.8.0](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.7.0...v0.8.0) (2026-12-31)


### Features

* a pending confirmed commit on Junos 20.4 is seen without a setting ([8bd75bd](https://github.com/Jitter00/multivendor-netconf-mcp/commit/8bd75bd6c7801a03e1a90457771d5adb38ae6ef0))
* a pending confirmed commit on Junos 20.4 is seen without a setting ([4f6cb32](https://github.com/Jitter00/multivendor-netconf-mcp/commit/4f6cb32f57847dc3c5e1ed1ec9327e538df7de48))

## [0.7.0](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.6.0...v0.7.0) (2026-12-31)


### Features

* log in with your own SSH key when the login is left empty ([35ee2bf](https://github.com/Jitter00/multivendor-netconf-mcp/commit/35ee2bf7142978a0efe9ae7f2e5f11220850b666))
* log in with your own SSH key when the login is left empty ([da9ac71](https://github.com/Jitter00/multivendor-netconf-mcp/commit/da9ac71d2f715604efe6427597f71c79593c05b8))

## [0.6.0](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.5.2...v0.6.0) (2026-12-30)


### Features

* on IOS XE an unconfirmed change is undone by the router alone ([9110177](https://github.com/Jitter00/multivendor-netconf-mcp/commit/9110177ce3889d3c73ec3a6443315f6cd3a9f772))
* on IOS XE an unconfirmed change is undone by the router alone ([f2e392e](https://github.com/Jitter00/multivendor-netconf-mcp/commit/f2e392eba3991e380b977634f0e8e5c7f719b7c2))

## [0.5.2](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.5.1...v0.5.2) (2026-12-29)


### Bug fixes

* take back only what the change wrote on IOS XE ([7a6a47a](https://github.com/Jitter00/multivendor-netconf-mcp/commit/7a6a47aa05f5f5ae00405fe28b73d2ab6554f5fe))
* take back only what the change wrote on IOS XE ([5d819af](https://github.com/Jitter00/multivendor-netconf-mcp/commit/5d819af06cc6ee7cc557117b88a45d6d3646a61c))

## [0.5.1](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.5.0...v0.5.1) (2026-12-14)


### Bug fixes

* leave others' candidate work alone on IOS XE and IOS XR, and do not confirm over others' changes on EOS ([ab43eb5](https://github.com/Jitter00/multivendor-netconf-mcp/commit/ab43eb515611817898660fd744d3e39e4c0b0246))
* leave others' candidate work alone on IOS XE and IOS XR, and do not confirm over others' changes on EOS ([6b8170a](https://github.com/Jitter00/multivendor-netconf-mcp/commit/6b8170aac8a3adb5ad7af7091954de542a839bd3))

## [0.5.0](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.4.3...v0.5.0) (2026-12-10)


### Features

* rollback_commit takes a pending confirmed commit back before its timer ([5bdfdab](https://github.com/Jitter00/multivendor-netconf-mcp/commit/5bdfdab43fcdeb7c85907526191a1e29a49fdcd1))
* rollback_commit takes a pending confirmed commit back before its timer ([b48473b](https://github.com/Jitter00/multivendor-netconf-mcp/commit/b48473b8d428c244ea33ba3daa74275444021237))

## [0.4.3](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.4.2...v0.4.3) (2026-12-07)


### Bug fixes

* every tool says what it may do ([d84ff6c](https://github.com/Jitter00/multivendor-netconf-mcp/commit/d84ff6c9275a3fad6671d7be6d79ee53556b2dc8))

## [0.4.2](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.4.1...v0.4.2) (2026-12-07)


### Bug fixes

* an EOS change that changed nothing can be confirmed ([9ba6f5d](https://github.com/Jitter00/multivendor-netconf-mcp/commit/9ba6f5d90b8777557df36d7815c3ae6d6d508828))
* an EOS change that changed nothing can be confirmed ([70cd105](https://github.com/Jitter00/multivendor-netconf-mcp/commit/70cd105388ca26daa57d1994697695daa5e8a4e2))

## [0.4.1](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.4.0...v0.4.1) (2026-12-05)


### Bug fixes

* the EOS watchdog looks for the change, not for any difference ([588ec99](https://github.com/Jitter00/multivendor-netconf-mcp/commit/588ec9957a8d16d419f88e716b955462bc971135))
* the EOS watchdog looks for the change, not for any difference ([6a0a600](https://github.com/Jitter00/multivendor-netconf-mcp/commit/6a0a600df1a93840d47292b08b2900fe05fc6751))

## [0.4.0](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.3.2...v0.4.0) (2026-12-05)


### Features

* Arista EOS, with a rollback timer in the switch's own scheduler ([eae8480](https://github.com/Jitter00/multivendor-netconf-mcp/commit/eae8480ec5b863f4f28ecc07830752c2e132ba66))
* Arista EOS, with a rollback timer in the switch's own scheduler ([2e8de33](https://github.com/Jitter00/multivendor-netconf-mcp/commit/2e8de33cea3ca704b855f6e6e6016648d4abeb9b))

## [0.3.2](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.3.1...v0.3.2) (2026-12-04)


### Bug fixes

* a router that does not answer in time is an error that names it ([8a856c6](https://github.com/Jitter00/multivendor-netconf-mcp/commit/8a856c681aaa933ddd33c9be08b844483d099c58))
* a router that does not answer in time is an error that names it ([542009d](https://github.com/Jitter00/multivendor-netconf-mcp/commit/542009d64795f6914f698ea6106e4c212d735a6c))

## [0.3.1](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.3.0...v0.3.1) (2026-12-04)


### Bug fixes

* a command the Cisco command line refuses is an error ([da893b9](https://github.com/Jitter00/multivendor-netconf-mcp/commit/da893b99269b93ff31d0bdcb46636f749cc69cef))
* a command the Cisco command line refuses is an error ([3b98f93](https://github.com/Jitter00/multivendor-netconf-mcp/commit/3b98f93bd5c5ffb7c10d6828c99dec306d2ff1d8))

## [0.3.0](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.2.0...v0.3.0) (2026-12-04)


### Features

* batch commands, per-call timeouts, a device list read again, and HTTP ([f97be19](https://github.com/Jitter00/multivendor-netconf-mcp/commit/f97be190a2876b9f4f1e1ecc592a57e008ee03ae))
* batch commands, per-call timeouts, a device list read again, and HTTP ([47cc511](https://github.com/Jitter00/multivendor-netconf-mcp/commit/47cc511abb06049011ee0dde46fe89987040bf13))

## [0.2.0](https://github.com/Jitter00/multivendor-netconf-mcp/compare/v0.1.0...v0.2.0) (2026-12-04)


### ⚠ BREAKING CHANGES

* host keys are checked by default. A router whose key is not in known_hosts is refused until the key is added or the check is turned off for that router.

### Features

* host key checking, safer logins, read-only mode, facts and state tools ([329ef3e](https://github.com/Jitter00/multivendor-netconf-mcp/commit/329ef3e53ec4987fb0311019e49d5ff8f286532a))
* refuse pipes and filter command output in the server ([32d55a5](https://github.com/Jitter00/multivendor-netconf-mcp/commit/32d55a54c81dbef9819e2feac05ce1387300ddc0))
* refuse pipes and filter command output in the server ([4a027b6](https://github.com/Jitter00/multivendor-netconf-mcp/commit/4a027b630d2e9f6ffee7cba4b36cb5e948eb1703))
* refuse pipes and filter command output in the server ([c3c3744](https://github.com/Jitter00/multivendor-netconf-mcp/commit/c3c3744159341a70fccee5b62ffe3c6e844e1bd7))
* the NETCONF MCP server, moved out of Holddown ([d53a727](https://github.com/Jitter00/multivendor-netconf-mcp/commit/d53a727d67f989c3b06cc08f14b201bfd8480ce4))


### Bug fixes

* check host keys on IOS XE and IOS XR over NETCONF ([b39bb5a](https://github.com/Jitter00/multivendor-netconf-mcp/commit/b39bb5ae0687930fcd492560e675191a3af470e5))
* check host keys on IOS XE and IOS XR over NETCONF ([23429d2](https://github.com/Jitter00/multivendor-netconf-mcp/commit/23429d20a4d056429fe17a7e4fda2b7c7c17dff3))
