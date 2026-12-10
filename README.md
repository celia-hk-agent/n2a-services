# N2A services

This repository owns the HTTP client, phone API contracts, task schemas, phone
business rules and transactional service. The default Python installation has
no third-party dependencies and does not import Harbor or the server.

```sh
python -m pip install .
python -c 'from n2a_protocol.client import N2AClient'
```

Install the peer orchestrator before installing the server extra from source:

```sh
python -m pip install ../n2a-orchestrator
python -m pip install '.[server,test]'
python -m pytest
python -m n2a_service serve --tasks /path/to/task_packages --runs /path/to/runs --port 3100
```

The server requires the orchestrator policy package. The client and API catalog
do not. `n2a_service.client` remains a compatibility import of
`n2a_protocol.client`, including transport exception identity. Interrupted writes
are never automatically replayed.

Task schemas live in `n2a_service/schemas` and are included in wheels. Use
`n2a_service.package.SCHEMAS` after installing the server dependencies. Phone
catalogs in `n2a_service/phone_data` are immutable package assets with a checked
content manifest. Catalog files use deterministic gzip; manifest hashes refer
to decompressed bytes. `n2a_service.assets.validate_phone_assets()` verifies all
catalogs using only the standard library. They do not require phone source or
a runtime generator.

The TypeScript files under `n2a/shared` belong to the public service/API contract.
Their type-only calendar and observation references are supplied by the phone
module during frontend assembly. Studio job and launch types belong to console.
The service Python installation does not require any frontend source.

`tests` contains transport, storage durability, approvals, failed-turn policy,
observation schemas, briefings and standalone runtime checks. Its small meeting
fixture is test data. Full task-suite, Studio,
Agent-bridge and Harbor export checks belong to the workspace integration suite.

Source provenance and asset hashes are recorded in [NOTICE](NOTICE).
