# tally

A small ledger of what a fleet of self-hosted apps spends on the Claude API.

Several apps share one monthly API credit, and each knows at most its own
usage. `tally` polls Anthropic's usage and cost API, attributes spend to each
app by its API key, and shows month to date against the credit, by app and by
model, with alerts before the credit runs out.

Nothing is built yet. The work is tracked as this repo's open `Prompt:`
issues.

## License

MIT
