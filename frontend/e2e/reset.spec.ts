import { test, expect, type Page } from '@playwright/test'

// A made-up user and token; every Supabase request is answered here, so no real account is involved.
const user = { id: '00000000-0000-4000-8000-000000000001', aud: 'authenticated', role: 'authenticated',
  email: 'someone@example.com', app_metadata: {}, user_metadata: {}, created_at: '2026-01-01T00:00:00Z' }

function recoveryLink() {
  const exp = Math.floor(Date.now() / 1000) + 3600
  const part = (o: object) => Buffer.from(JSON.stringify(o)).toString('base64url')
  const token = `${part({ alg: 'HS256', typ: 'JWT' })}.${part({ sub: user.id, exp, aal: 'aal1' })}.c2ln`
  return `/reset-password#access_token=${token}&expires_at=${exp}&expires_in=3600&refresh_token=r&token_type=bearer&type=recovery`
}

async function fakeSupabase(page: Page) {
  const headers = { 'access-control-allow-origin': '*', 'access-control-allow-headers': '*', 'access-control-allow-methods': '*' }
  await page.route(/supabase\.co/, (r) => r.request().method() === 'OPTIONS'
    ? r.fulfill({ status: 204, headers })
    : r.fulfill({ status: 200, headers, json: r.request().url().includes('/auth/v1/user') ? user : [] }))
}

test('a valid reset link opens the form', async ({ page }) => {
  await fakeSupabase(page)
  await page.goto(recoveryLink())
  await expect(page.getByRole('heading', { name: 'Choose a new password' })).toBeVisible()
})

test('a valid reset link still works when the page code arrives after the link was read', async ({ page }) => {
  await fakeSupabase(page)
  await page.route(/ResetPassword.*\.(js|tsx)/, async (r) => {
    await new Promise((done) => setTimeout(done, 1500))
    await r.continue()
  })
  await page.goto(recoveryLink())
  await expect(page.getByRole('heading', { name: 'Choose a new password' })).toBeVisible({ timeout: 10_000 })
})

test('an expired reset link is refused', async ({ page }) => {
  await fakeSupabase(page)
  await page.goto('/reset-password#error=access_denied&error_code=otp_expired&error_description=expired')
  await expect(page.getByRole('alert')).toContainText('has expired')
})
