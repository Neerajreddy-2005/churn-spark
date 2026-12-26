import { createClient } from '@supabase/supabase-js'

const url = import.meta.env.VITE_SUPABASE_URL as string | undefined
const key = import.meta.env.VITE_SUPABASE_PUBLISHABLE_KEY as string | undefined

if (!url || !key) {
  throw new Error('Missing VITE_SUPABASE_URL or VITE_SUPABASE_PUBLISHABLE_KEY (see .env.example)')
}

// Read here, before createClient strips the URL (the reset page's code loads too late for that): did the link carry a recovery
// token (implicit flow: #...type=recovery, PKCE: ?code=) or an error (expired / already used)?
function readLink() {
  const hash = new URLSearchParams(window.location.hash.replace(/^#/, ''))
  const query = new URLSearchParams(window.location.search)
  return {
    failed: hash.has('error') || hash.has('error_code') || query.has('error') || query.has('error_code'),
    hasToken: hash.get('type') === 'recovery' || query.has('code'),
  }
}

export const recoveryLink = readLink()

// Publishable key only; every query runs as the signed-in user under RLS.
export const supabase = createClient(url, key)
