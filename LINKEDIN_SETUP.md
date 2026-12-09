# LinkedIn Marketing — setup

The ERP's LinkedIn Marketing page (Marketing → LinkedIn Marketing) lets you
compose, schedule and publish posts to the E-Safe LinkedIn **company page**.
Publishing uses LinkedIn's official Community Management API — there is no
way to post programmatically without it, and LinkedIn does not grant that
product automatically.

## 1. Create a LinkedIn Developer app

1. Go to https://www.linkedin.com/developers/apps → **Create app**.
2. Fill in the app name, your LinkedIn company page as the "Associated
   LinkedIn Page", and upload a logo (required).
3. Under the **Auth** tab, note the **Client ID** and **Client secret**.
4. Under **Auth** → **OAuth 2.0 settings** → add an **Authorized redirect
   URL**:
   ```
   https://<your-erp-domain>/api/v1/linkedin-marketing/oauth/callback
   ```
   (for local dev: `http://localhost:8000/api/v1/linkedin-marketing/oauth/callback`)

## 2. Request the Community Management API product

1. In the app's **Products** tab, request **"Community Management API"**.
2. LinkedIn reviews this manually — approval is not guaranteed and can take
   days. You'll need to describe the use case (posting company updates from
   an internal tool) and may need to verify you're an admin of the company
   page.
3. Posting will not work until this is approved. Everything else (drafting,
   scheduling, viewing history) works regardless.

## 3. Find your organization ID

Open your company page's admin view — the URL looks like:
```
https://www.linkedin.com/company/12345678/admin/
```
`12345678` is your `LINKEDIN_ORGANIZATION_ID`.

## 4. Configure the backend

Add to `ERP/backend/.env` (or the hosting platform's env vars):

```
LINKEDIN_CLIENT_ID=<from step 1>
LINKEDIN_CLIENT_SECRET=<from step 1>
LINKEDIN_ORGANIZATION_ID=<from step 3>
# Optional — only if the derived default (BASE_URL + /api/v1/linkedin-marketing/oauth/callback) is wrong:
LINKEDIN_REDIRECT_URI=https://<your-erp-domain>/api/v1/linkedin-marketing/oauth/callback
```

Restart the backend.

## 5. Connect the company page

1. Open the LinkedIn Marketing page in the ERP as an **admin** user.
2. Click **Connect LinkedIn** and approve the consent screen as a page
   admin.
3. The page should show "Connected" afterwards. The access token is stored
   server-side (table `linkedin_connection`) — no credentials live in the
   browser.

## 6. Enable scheduled publishing (optional)

Drafting and "Publish now" work without this. To make the "Schedule for
later" option actually fire on time, add a Railway Cron Job (or any
scheduler) that runs, every 15 minutes:

```
python -m app.jobs.linkedin_publish
```

Without this cron job, scheduled posts stay queued until someone opens the
page and clicks "Publish now" manually.

## Notes / limits

- LinkedIn access tokens last ~60 days; a refresh token is stored and used
  automatically if your app has refresh-token rotation enabled. If it
  expires without a refresh token, reconnect from the page.
- Posting as a **personal profile** instead of the company page is a
  separate, more restricted LinkedIn product and is not implemented here.
- Images are resized to a max of 1200px and re-encoded as JPEG before being
  uploaded to LinkedIn.
