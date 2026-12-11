# LinkedIn Poster

Write a post on your computer and publish it straight to your LinkedIn profile, with no copy and paste.
It uses LinkedIn's official API and needs only Python 3.9+ (no packages to install).

- Web app: a compose box with a character counter, Anyone / Connections-only visibility, and an optional image with alt text
- Command line: `python linkedin_poster.py post "Hello LinkedIn"`

## One-time setup (about 5 minutes)

1. Go to <https://www.linkedin.com/developers/apps> and click **Create app**.
   LinkedIn asks for a Company Page to link it to. Any page you admin works, and you can create a simple one.
2. In the app's **Products** tab, add both of these. They're approved instantly:
   - **Share on LinkedIn** (grants `w_member_social`)
   - **Sign In with LinkedIn using OpenID Connect** (grants `openid profile`)
3. In the **Auth** tab:
   - Under **Authorized redirect URLs**, add `http://localhost:8000/callback`
   - Copy the **Client ID** and **Primary Client Secret**
4. In this folder:
   ```bash
   cp .env.example .env
   # edit .env and paste in your Client ID and Client Secret
   ```

## Use it

```bash
python linkedin_poster.py
```

This opens <http://localhost:8000>. Click **Sign in with LinkedIn**, approve, then write your post and click **Post to LinkedIn**.

From the terminal:

```bash
python linkedin_poster.py login                      # sign in once
python linkedin_poster.py post "My first automated post #python"
python linkedin_poster.py post -f draft.txt --image chart.png --alt "Q3 growth chart"
cat draft.txt | python linkedin_poster.py post -y    # -y skips the confirmation
python linkedin_poster.py post "Just for my network" --connections
python linkedin_poster.py whoami
python linkedin_poster.py logout
```

## Notes

- The access token is saved in `~/.linkedin_poster/token.json` (readable only by you) and lasts about 60 days.
  After that, you sign in again.
- The app binds to `127.0.0.1` only and refuses cross-origin requests, so other websites can't post through it.
- Posts can be up to 3,000 characters. Images can be JPG, PNG or GIF, up to 8 MB.
- Characters like `( ) [ ] @ * _` are escaped automatically, because LinkedIn's API otherwise cuts posts off at them.
  `#hashtags` still work. Writing `@name` posts plain text; it doesn't tag the person.
- If you see `LinkedIn API error 426` or a message about the version, set `LINKEDIN_API_VERSION` in `.env`
  to a recent month (for example `202610`). LinkedIn supports each version for about a year.
- Posting to a **Company Page** needs the `w_organization_social` scope, which requires LinkedIn's
  Community Management API approval. This app posts to your personal profile.
