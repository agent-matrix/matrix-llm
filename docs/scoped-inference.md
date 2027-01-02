# Scoped inference

`PolicyRouter.for_task` is a one-use Python entry point for a host that has resolved a grant. The public HTTP gateway, embeddings and ordinary `decide` calls retain their current behavior. A constrained host must use this entry point exclusively and return unavailable if it cannot establish a trusted profile.

## Host inputs

- Resolve the tenant and task from the authenticated session. Set the exact provider-native model ID, approved internal provider keys, data class, local-only flag, absolute monotonic deadline, integer cost ceiling and one to three total attempts. Convert the remaining wall-clock budget once at admission.
- Supply a trusted inventory of fixed provider instances, model, permitted data classes, locality and an upper cost bound in the same units as the ceiling. The object must match the one registered in the router. A provider name alone cannot establish locality. Do not mark an instance with remote relays, dynamic routing, hidden retries or unbounded cost as a local fixed provider. Omit unverified instances.
- Supply an `active` callback that rechecks the exact tenant, task, policy, budget and stop state without probing providers. It must return True. A missing grant or failed check stops the route.

```python
route = router.for_task(profile, approved_inventory, active=grant_still_valid)
content = await route.chat(model=profile.model, messages=messages)
```

The normal chat result is a string. An explicit provider prefix also pins the route. Only an eligible connection failure before send can try another authorized provider. Each attempted request reserves its conservative maximum cost against the original ceiling. Read `route.attempts` for the decision, opaque attempt ID, reserved amount and outcome, including on failure. Missing observed usage stays unknown. No user text or raw provider errors are recorded.

For streaming, register a fixed provider adapter whose `bind_stream(attempt_id)` constructs a fresh LM-045 BoundChat. Pin a single backend to the offering's `stream_backend`, the task ID to its request ID and the approved token budget in its binding. The stream yields the original chunks. On `Interrupted`, retain the partial result with a visible interruption. Close on abandonment with `contextlib.aclosing`. Never splice a new generation into that stream.

## Replay and rollback

Run `python -m pytest -q tests/test_lm_provider_eligibility.py`. Add OllaBridge's `src` at `d781b6ea5a31f61cb801590d5735d8156661e69b` to PYTHONPATH and set `MATRIX_BOUND_CHAT=1` for interrupted, complete, closed and cancelled streams. The integration uses a mock HTTP transport and zero live credentials. Disable task admission to roll back. Never redirect a constrained request through the unrestricted chain.
