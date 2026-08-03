export type Source = { source_id: string; title: string; author: string; source_key: string; local_chapters: number; corpus_segments: number }
export type Chapter = { chapter_id: string; title: string; number: string | number; review_status: string; corpus_segments: number }
export type Stage = { stage: string; object_type: string; layer: string; object_count: number; state: string; plan_id: string; batch_count: number; completed_batches: number }
export type Plan = { plan_id: string; stage: string; object_type: string; state: string; source: string; chapter: string; object_count: number; batch_count: number; completed_batches: number; created_at: string }
export type Dashboard = { counts: Record<string, number>; stages: Stage[]; plans: Plan[]; evidence_scopes: EvidenceScope[] }
export type EvidenceScope = { scope_id: string; name?: string; target?: { source?: string; chapter?: string }; snapshot_count: number; latest_snapshot_id: string; latest_complete?: boolean; latest_policy_current?: boolean }
export type Job = { job_id: string; operation: string; state: string; error: string; created_at: string; completed_at: string; result: Record<string, unknown>; events?: Array<{ event_seq: number; level: string; message: string; created_at: string }> }
export type Preview = { preview_token: string; operation: string; result: Record<string, unknown>; impact_count: number; expires_at: string }

export type Contributor = {
  contributor_id: string
  display_name: string
  status: string
  created_at: string
  last_used_at: string
  access_token?: string
  access_path?: string
}

export type Submission = {
  submission_id: string
  contributor_id: string
  original_name: string
  stored_path: string
  file_hash: string
  file_size: number
  media_type: string
  metadata: Record<string, string | boolean>
  checks: Record<string, any>
  status: string
  submitted_at: string
  reviewed_at: string
  reviewed_by: string
  decision_note: string
  accepted_paths: Record<string, string>
}
