/**
 * A contact given in the chat after the visit already sent the site's quote form (tracking audit, 7 Dec 2026).
 *
 * From 27 Nov to 3 Dec 2026, 57 of 95 computer sessions with `chat_channel_given` had sent the quote form first: the
 * same person, already a lead, giving the chat their contact too. Counted as chat contacts they made the chat look as
 * if it brought leads the form had already brought. `chat_channel_given` now says so with `after_form: true`; the key is
 * absent otherwise, so every existing chart reads as before. Only the fact, never what the form held.
 *
 * Pure: the caller passes how it knows the form was sent (proactive.ts quoteSentInVisit, this tab's visit).
 */
export function afterFormProps(formSent: () => boolean): { after_form?: true } {
  try {
    return formSent() ? { after_form: true } : {}
  } catch {
    return {} // the visit's record could not be read: nothing is claimed
  }
}
