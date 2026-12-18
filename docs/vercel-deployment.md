# Deploying G-SAMS on Vercel

Import the GitHub repository in Vercel, choose the Django preset if prompted, and use the repository root. Vercel loads the Django application and collects static assets using `STATIC_ROOT`.

Set the following Vercel environment variables for the deployment environment.

| Variable | Value |
| --- | --- |
| `DATABASE_URL` | Pooled PostgreSQL connection URL for runtime requests. With Neon, use the pooled URL whose host includes `-pooler`. |
| `DATABASE_URL_UNPOOLED` | Direct PostgreSQL connection URL used by the Vercel build for schema setup and migrations. |
| `GSAMS_GITAM_DATABASE_URL` | Optional separate PostgreSQL connection URL for the GITAM master tables. Defaults to `DATABASE_URL`. |
| `GSAMS_SECRET_KEY` | A stable Django secret key |
| `GSAMS_ENCRYPT_KEY` | A stable Fernet key. Use the original key when migrating data encrypted with it. |
| `GSAMS_ALLOWED_HOSTS` | Optional comma-separated custom hostnames without a scheme |
| `GSAMS_PUBLIC_BASE_URL` | Optional canonical public URL, including `https://`; used for classroom report links in email. When omitted, Vercel's production URL is used. |

Leave `GSAMS_PUBLIC_BASE_URL` unset to use Vercel's production URL automatically. If the variable is already set to the previous host, update it to the current Vercel production URL or custom domain.

Runtime requests use the pooled `DATABASE_URL`. The application sets `search_path` transaction-locally so Neon PgBouncer can safely serve each request from a different PostgreSQL connection. Production builds use the direct `DATABASE_URL_UNPOOLED` connection to create the `gsams_app` schema and run migrations. Django reads the unmanaged GITAM master tables through the separate GITAM connection. Import approved user and application records into `gsams_app` and provision the master tables separately. The local SQLite files are excluded from Git.

After the deployment succeeds, its production URL appears on the Vercel project dashboard.
