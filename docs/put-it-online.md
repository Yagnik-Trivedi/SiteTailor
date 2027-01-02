# Put your site online

In the studio, press **Save as a folder**. You get a folder in `exports/` with your pages in a folder called `site`. The editable original stays in `workspaces/`.

## The quick way

1. Open [Cloudflare Drop](https://www.cloudflare.com/drop/) or [Netlify Drop](https://app.netlify.com/drop).
2. Drag the folder called `site` onto the page. You get a web address.
3. Sign up there within an hour to keep it. Without an account the site is taken down.

Create the account yourself on the host's own page, and never give your password to an app or a helper. Free plans have limits and rules that can change, so read the host's terms, above all for a business.

GitHub Pages is [not meant for running an online business](https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits), and Vercel's free plan is [for non-commercial use only](https://vercel.com/docs/limits/fair-use-guidelines).

## Change it later

1. Open the site in the studio. If it was finished, press **Open it again to change it**.
2. Ask for the change, look at before and after, and press **Check again**.
3. Save it as a folder and upload the new `site` folder to the same site in your host's dashboard.

## Your own web address

Buy a domain, such as `yourshop.in`, from any registrar. It is usually paid every year, so check the renewal price. Then follow your host's steps for a custom domain. The site itself needs no rented server.

## Keep a backup

Backups are not made automatically. To save one project and its undo history in a single file, run:

```bash
sitetailor backup <run_id>
```

You can restore it on this or another computer with:

```bash
sitetailor restore <file>
```

Keep your backup file in a safe place, because the live site alone cannot be edited in the studio again. Only restore backup files from people you trust.
