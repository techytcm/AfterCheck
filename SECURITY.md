# Security

Use the project's private vulnerability reporting channel if enabled. Otherwise arrange a private channel with the repository owner before sharing sensitive details. Keep proof data synthetic. Include version, impact, minimal reproduction and any mitigation tested. Avoid public disclosure of credentials or affected records.

Run only isolated demo data in the default Compose stack. Production requires verified TLS, a trusted reverse proxy with shared rate limits, protected PostgreSQL credentials and an explicit outbound network policy. The operator CLI has direct database access. Restrict its execution and record individual operator identities. Use one project per environment. Follow [operations](docs/operations.md) to rotate credentials, recover from backup and limit retention. Treat dumps and incident exports as private.

The browser may call the integrating application's authenticated business API only. Never embed project keys in browser code, mobile apps, HTML, hydration data, public build variables, cookies, browser storage, service workers or telemetry. Protect server secret files and keep real credentials outside source trees, images and logs.
