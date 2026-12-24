astra_client_bundle
===================

astra_system_prompt.txt   <- the ONLY file whose contents are ever sent to the model.
                             Send it verbatim as the system prompt of every session,
                             byte-identical, so provider-side prompt caching applies.

internal_docs/            <- for the human/operator only. NEVER send these to the
                             model: they describe the API and would contradict or
                             leak beyond the play-money framing.

Per decision, send ONLY:
  {"hand": <hand id>, "state": { ...anonymized state object verbatim... }}

Full contract, response rules, and fallback policy: internal_docs/ASTRA_CLIENT.md.
