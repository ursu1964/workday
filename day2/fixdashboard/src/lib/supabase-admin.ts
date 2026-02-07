import 'server-only';
import { createClient } from '@supabase/supabase-js';

// Service role client for webhooks and admin operations (server-only)
export function createServiceSupabaseClient() {
  return createClient(
    process.env.NEXT_PUBLIC_SUPABASE_URL!,
    process.env.SUPABASE_SERVICE_KEY!
  );
}
