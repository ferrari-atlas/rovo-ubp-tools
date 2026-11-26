# Rovo usage tools

Small command-line tools for working with Rovo credit usage in Atlassian Administration. Both are plain Python 3 with nothing to install.

| Tool | What it does |
|---|---|
| [rovo-usage-limits](rovo-usage-limits/README.md) | Set, change and remove monthly Rovo credit limits for users and groups, using the Meters API. |
| [rovo-usage-report](rovo-usage-report/README.md) | Add an agent name column to the Rovo credits usage CSV export. |

## Disclaimer

These are community tools, not official Atlassian products. They are provided as is, without warranty and without support, under the [Apache License 2.0](LICENSE). Use them at your own risk.

The usage limits tool changes real settings in your organisation. Always run it with `--dry-run` first and review the result before applying it.

## Questions

Questions? Join the Rovo conversation in the [Atlassian Community](https://community.atlassian.com), or the Forge conversation in the [Atlassian Developer Community](https://community.developer.atlassian.com).

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and the [Code of Conduct](CODE_OF_CONDUCT.md).
