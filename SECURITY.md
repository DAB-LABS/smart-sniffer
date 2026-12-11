# Security Policy

## Reporting a vulnerability

Please report it privately through GitHub: open the repository's **Security** tab and click **Report a vulnerability**, or go straight to https://github.com/DAB-LABS/smart-sniffer/security/advisories/new.

Only the maintainers see the report. Please do not open a public issue for a security problem.

## What to include

- What the problem is
- Steps to reproduce
- What an attacker could do with it
- A suggested fix, if you have one

## Scope

SMART Sniffer handles bearer token authentication between the agent and the Home Assistant integration. Security-relevant areas include:

- **Token handling** in the Go agent (`agent/main.go`) and the integration (`coordinator.py`, `config_flow.py`)
- **The agent's HTTP server**, which listens on a configurable port and serves drive health data
- **The installers** (`install.sh`, `install.ps1`), which run with elevated privileges and download binaries from GitHub

## Response

We aim to acknowledge a report within 48 hours, and to provide a fix or a mitigation plan within 7 days for a confirmed vulnerability.
