# ECS CPU and memory

The root Makefile supplies `TASK_CPU` in ECS CPU units (1024 = 1 vCPU) and
`TASK_MEMORY` in MiB per task. The task templates require both inputs with
[`must_env`](https://github.com/kayac/ecspresso/tree/v2.8.7#template-syntax).
Task fields remain JSON strings. Container fields remain JSON integers.

| Service / template directory | Sandbox CPU / MiB | Production CPU / MiB |
| --- | --- | --- |
| `karrio-api` / `api` | 1024 / 2048 | 1024 / 3072 |
| `karrio-worker` / `worker` | 1024 / 2048 | 1024 / 2048 |
| `karrio-dashboard` / `dashboard` | 256 / 512 | 256 / 512 |

These values follow the 19 October 2026 cost audit. API and worker CPU stay at
1024 because observed peaks reached 100%. Production API memory uses 3072 MiB
because observed use reached approximately 60% of 4096 MiB.

Each task has one container, no sidecars, and no memory reservation. Container CPU
and hard memory limits use the task inputs. If you add a sidecar, allocate its
resources within the task budget. Worker concurrency remains unchanged.

Use `make <command>_<environment>_<service>` from the repository root:

- Commands: `render`, `diff`, `verify`, `deploy`.
- Environments: `sandbox`, `production`.
- Services: `api`, `worker`, `dashboard`.

For example, `make render_production_api` renders the production API task.
All four commands use the same environment-specific inputs. Worker targets use
the API image. To override an allocation, use named Makefile variables:

```sh
make render_production_api PRODUCTION_KARRIO_API_TASK_CPU=1024 PRODUCTION_KARRIO_API_TASK_MEMORY=4096
```

Direct ecspresso calls must supply `TASK_CPU`, `TASK_MEMORY`, and `IMAGE_URI`.
Missing or empty resource inputs stop rendering. No resource defaults are set
in the templates. Use the Makefile targets to select the environment values.

`render` reads the configured Terraform state. `diff` also reads ECS state.
`verify` checks AWS resources with secret retrieval and log writes disabled.
These commands require the selected AWS profile. `deploy` changes ECS and must
only be run with deployment authorisation.

The allocations follow the [AWS Fargate task CPU/memory table](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html)
and [container resource parameters](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/task_definition_parameters.html).

## Shared Huey queue

The API and worker use the same API image and the same Redis primary endpoint
in each environment. Both use the Karrio API security group. The existing
OpenTofu output `redis_endpoint_address` supplies the TLS hostname on port 6379.

- The API starts Gunicorn with `DETACHED_WORKER=true`. It still runs migrations.
  Set `TOKEN_AUTH_CACHE_TTL=0` to keep checking API tokens on each request
  when Redis is enabled.
- The worker starts `karrio run_huey -w 2` directly. It has no HTTP listener.
  Look for the `karrio-worker` stream prefix in the Karrio API log group.
- [Huey](../../apps/api/karrio/server/settings/workers.py) uses database 0
  and the queue name `default`. It ignores the URL path. The `/1` selects
  database 1 for the [Django cache](../../apps/api/karrio/server/settings/cache.py).
  Reserve that database for this cache. Clearing it can delete all keys in it.

Keep one scheduler per environment. The worker service stops the old task
before it starts a replacement. Jobs can wait in Redis during this gap.
A periodic run can be missed. If you need more consumers, run them in a
separate service with `--no-periodic`. [dumb-init](https://github.com/Yelp/dumb-init#signal-rewriting)
converts SIGTERM to SIGINT so [Huey](https://huey.readthedocs.io/en/latest/consumer.html)
can finish active jobs. ECS allows up to 120 seconds before it forces a stop.

### First deployment

1. Start in sandbox. Select the same published API image for both services.
   Use `GIT_SHA=<published-tag>` with each Makefile target. To keep an existing
   4 GiB sandbox API allocation, add `SANDBOX_KARRIO_API_TASK_MEMORY=4096`
   to the sandbox API targets. Review both diffs before deployment.
2. Choose a quiet period outside scheduled jobs. Check that the old API
   has finished its local SQLite jobs, including scheduled retries. These jobs
   do not move to Redis. Pause new work if necessary.
3. Deploy the worker first. Check for `Huey consumer started` and Redis
   connection errors. Deploy the API promptly. The old API still schedules
   periodic jobs until it stops.
4. Trigger a test event in sandbox and confirm that the worker processes it
   once. Check the API health endpoint. Repeat the rollout in production
   only after the sandbox checks pass.

For rollback, restore the old API first. Let the worker finish queued and
scheduled Redis jobs before restoring the old worker. Avoid scheduled job
times while both schedulers are active.
