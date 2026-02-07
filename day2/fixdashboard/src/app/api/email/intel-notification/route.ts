import { NextRequest, NextResponse } from 'next/server';
import { createServiceSupabaseClient } from '@/lib/supabase-admin';
import { createServerSupabaseClient } from '@/lib/supabase-server';
import { sendEmail, getIntelDropNotificationEmail } from '@/lib/email';

export const dynamic = 'force-dynamic';
export const maxDuration = 60;

function getSupabaseAdmin() {
  return createServiceSupabaseClient();
}

async function requireAdmin(request: NextRequest) {
  const supabase = await createServerSupabaseClient();
  const { data: { user }, error } = await supabase.auth.getUser();

  if (error || !user) {
    return { ok: false, response: NextResponse.json({ error: 'Unauthorized' }, { status: 401 }) } as const;
  }

  const adminSupabase = getSupabaseAdmin();
  const { data: participant } = await adminSupabase
    .from('participants')
    .select('id, is_admin')
    .or(`auth_user_id.eq.${user.id},email.eq.${user.email}`)
    .single();

  if (!participant?.is_admin) {
    return { ok: false, response: NextResponse.json({ error: 'Admin access required' }, { status: 403 }) } as const;
  }

  return { ok: true } as const;
}

interface IntelDrop {
  id: string;
  title: string;
  content: string;
  classification: 'INFO' | 'ALERT' | 'URGENT' | 'CLASSIFIED';
  day: number;
}

interface Participant {
  id: string;
  name: string;
  email: string;
  email_notifications: boolean;
}

export async function POST(request: NextRequest) {
  try {
    const auth = await requireAdmin(request);
    if (!auth.ok) return auth.response;

    const { intelDropId } = await request.json();

    if (!intelDropId) {
      return NextResponse.json({ error: 'Intel Drop ID is required' }, { status: 400 });
    }

    const supabase = getSupabaseAdmin();

    // Fetch the Intel Drop
    const { data: intelDrop, error: intelError } = await supabase
      .from('intel_drops')
      .select('id, title, content, classification, day')
      .eq('id', intelDropId)
      .single();

    if (intelError || !intelDrop) {
      return NextResponse.json({ error: 'Intel Drop not found' }, { status: 404 });
    }

    const intel = intelDrop as IntelDrop;

    // Get all participants who have email notifications enabled
    const { data: participants, error: participantsError } = await supabase
      .from('participants')
      .select('id, name, email, email_notifications')
      .eq('email_notifications', true)
      .not('email', 'is', null);

    if (participantsError) {
      console.error('Error fetching participants:', participantsError);
      return NextResponse.json({ error: 'Failed to fetch participants' }, { status: 500 });
    }

    const results = {
      total: participants?.length ?? 0,
      sent: 0,
      failed: 0,
      errors: [] as string[],
    };

    // Send email to each participant
    for (const participant of (participants as Participant[]) || []) {
      if (!participant.email) continue;

      try {
        const emailContent = getIntelDropNotificationEmail({
          participantName: participant.name,
          intelTitle: intel.title,
          intelClassification: intel.classification,
          intelPreview: intel.content.substring(0, 150) + (intel.content.length > 150 ? '...' : ''),
        });

        const result = await sendEmail({
          to: participant.email,
          subject: emailContent.subject,
          html: emailContent.html,
        });

        if (result.success) {
          results.sent++;
        } else {
          results.failed++;
          results.errors.push(`${participant.email}: ${result.error}`);
        }
      } catch (err) {
        results.failed++;
        results.errors.push(`${participant.email}: ${err instanceof Error ? err.message : 'Unknown error'}`);
      }
    }

    console.log(`Intel notification sent: ${results.sent}/${results.total} successful`);

    return NextResponse.json({
      success: true,
      results,
    });
  } catch (error) {
    console.error('Intel notification error:', error);
    return NextResponse.json({ error: 'Internal server error' }, { status: 500 });
  }
}

// GET endpoint to trigger notification for all unreleased intel drops that should be released
export async function GET(request: NextRequest) {
  try {
    // Verify cron secret for security (fail closed if missing)
    const cronSecret = process.env.CRON_SECRET;
    if (!cronSecret) {
      return NextResponse.json({ error: 'Cron secret not configured' }, { status: 503 });
    }

    const authHeader = request.headers.get('authorization');
    if (authHeader !== `Bearer ${cronSecret}`) {
      return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
    }

    const supabase = getSupabaseAdmin();

    // Find intel drops that were just released and haven't had notifications sent
    // We'll use a metadata field to track if notification was sent
    const { data: recentlyReleased, error: fetchError } = await supabase
      .from('intel_drops')
      .select('id, title, classification, released_at, notification_sent')
      .eq('is_released', true)
      .eq('notification_sent', false)
      .not('released_at', 'is', null);

    if (fetchError) {
      console.error('Error fetching released intel:', fetchError);
      return NextResponse.json({ error: 'Failed to fetch intel drops' }, { status: 500 });
    }

    if (!recentlyReleased || recentlyReleased.length === 0) {
      return NextResponse.json({
        success: true,
        message: 'No new intel drops to notify about',
        processed: 0,
      });
    }

    const results = [];

    for (const intel of recentlyReleased) {
      // Send notifications for this intel drop
      const response = await fetch(`${process.env.NEXT_PUBLIC_APP_URL || 'http://localhost:3000'}/api/email/intel-notification`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ intelDropId: intel.id }),
      });

      const result = await response.json();

      // Mark as notification sent
      await supabase
        .from('intel_drops')
        .update({ notification_sent: true })
        .eq('id', intel.id);

      results.push({
        intelId: intel.id,
        title: intel.title,
        ...result,
      });
    }

    return NextResponse.json({
      success: true,
      processed: results.length,
      results,
    });
  } catch (error) {
    console.error('Intel notification cron error:', error);
    return NextResponse.json({ error: 'Internal server error' }, { status: 500 });
  }
}
