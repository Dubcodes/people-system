# Production deployment

Production source is checked out at `/home/mainuser/people-system`. The application bind mount is `/home/mainuser/people-system/app:/app`; PostgreSQL data is stored in `/home/mainuser/people-system/postgres`.

Git is authoritative for application source. The Portainer Web Editor stack remains authoritative for container lifecycle and runtime configuration. Do not casually run this repository's `docker compose up` on production: it is not the current production stack. Runtime media and database directories are not Git-controlled.

Frame Pull is configured only at runtime with `FRAME_PULL_BASE_URL` and `FRAME_PULL_API_TOKEN`. The People backend alone reads the bearer token; browser pages use People APIs protected by the Edit PIN and must never receive the bridge URL token.

For a safe future source deployment:

1. Verify the production working tree is clean.
2. Record the current rollback SHA.
3. Take database/source backups as appropriate.
4. Stop the active application containers in Portainer.
5. Run `git fetch`.
6. Verify the intended `origin/master` SHA.
7. Run `git pull --ff-only`.
8. Verify clean status.
9. Use Portainer to recreate/start the intended application containers.
10. Inspect Uvicorn logs.
11. Smoke-test the Viewer and shared state.
12. Roll back by SHA if necessary.
