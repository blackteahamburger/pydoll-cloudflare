# Disclaimer for pydoll-cloudflare

> **AUTOMATIC CLICKS ON CLOUDFLARE VERIFICATION CHECKBOXES ARE ENABLED BY DEFAULT.**
>
> Pass `auto_click=False` to `navigate` to leave verification to the page
> or the user. This setting applies to both Challenge Pages and embedded
> Turnstile forms.

## Browser automation and authorization

pydoll-cloudflare operates in a browser tab you supply. If your application
acts on someone else's behalf, explain when it may attempt to click a
verification checkbox and obtain that person's permission before doing so.

**USER AUTHORIZATION DOES NOT REPLACE THE WEBSITE OPERATOR'S PERMISSION.**
Check each site's terms and use only the forms of automation it permits.
Disabling automatic clicks still allows the library to navigate the tab
and wait for the page to change.

## Verification results

Cloudflare [does not support automated browsers for solving production
challenges](https://developers.cloudflare.com/cloudflare-challenges/reference/supported-browsers/).
Successful verification is not guaranteed.

The `challenged` and `embedded_turnstile` flags report what the library
detected. Neither confirms that PyDoll clicked a checkbox or that a site
accepted the request. Even if a Turnstile response field contains a value,
the site must still [validate the response on its server](https://developers.cloudflare.com/turnstile/get-started/server-side-validation/).

## Independence

pydoll-cloudflare is an independent project. It is not affiliated with,
sponsored by, or endorsed by Pydoll or Cloudflare.

## Software warranty and liability

**THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND.**
The [MIT License](LICENSE) sets out the full warranty disclaimer and
limitation of liability for pydoll-cloudflare. This notice does not change
the license terms.
