import React from 'react'

const REC = {
  READY_FOR_APPROVAL: ['Ready for approval', 'ok'],
  DISPUTE_RECOMMENDED: ['Dispute recommended', 'bad'],
  HUMAN_REVIEW: ['Human review', 'warn'],
}
const STATE = { OPEN: 'neutral', NEEDS_REVIEW: 'warn', APPROVED: 'ok', DISPUTED: 'bad' }
const OUTCOME = { PASS: ['Pass', 'ok'], ISSUE: ['Issue', 'bad'], NEEDS_INFO: ['Needs info', 'warn'], BLOCKED: ['Blocked', 'warn'], INFO: ['Info', 'neutral'] }

export const RecBadge = ({ value }) => { const [t, c] = REC[value] || [value, 'neutral']; return <span className={`badge ${c}`}>{t}</span> }
export const StateBadge = ({ value }) => <span className={`badge outline ${STATE[value] || 'neutral'}`}>{value?.replace('_', ' ')}</span>
export const OutcomeBadge = ({ value }) => { const [t, c] = OUTCOME[value] || [value, 'neutral']; return <span className={`badge ${c}`}>{t}</span> }
