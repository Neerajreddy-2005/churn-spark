import { test, expect } from '@playwright/test'

// The back end is on a free tier that pauses: with every Supabase request failing, a visitor still gets results.
test.beforeEach(({ page }) => page.route(/supabase\.co/, (r) => r.abort()))

test('sample results load without Supabase', async ({ page }) => {
  await page.goto('/login')
  await page.getByRole('link', { name: 'See sample results' }).click()
  await expect(page.getByRole('heading', { name: 'Sample results' })).toBeVisible()
  await expect(page.locator('.kpi').first()).toContainText('7,043')
  await expect(page.locator('tbody tr')).toHaveCount(6)
  await expect(page.locator('.bar')).toHaveCount(14)
})

test('sign-in says the server is unreachable, not that the password is wrong', async ({ page }) => {
  await page.goto('/login')
  await page.locator('input[type=email]').fill('someone@example.com')
  await page.locator('input[type=password]').fill('any-password-1!')
  await page.getByRole('button', { name: 'Sign in' }).click()
  await expect(page.getByRole('alert')).toContainText("can't be reached")
})
