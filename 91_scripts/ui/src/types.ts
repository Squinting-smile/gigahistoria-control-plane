export type Source = { source_id: string; title: string; author: string; source_key: string; local_chapters: number; corpus_segments: number }
export type Chapter = { chapter_id: string; title: string; number: string | number; review_status: string; corpus_segments: number }
export type Stage = { stage: string; object_type: string; layer: string; object_count: number; state: string; plan_id: string; batch_count: number; completed_batches: number }
export type StageReadiness = { stage: string; object_type: string; state: string; ready: boolean; blocker: string; previous_stage: string; gate: Record<string, unknown> }
export type PullResult = { approved?: number; rejected?: number; needs_revision?: number; incomplete?: number; conflicts?: number }
export type Reviewer = { name: string; open_id: string }
export type OperatorIdentity = { actor_id: string; actor_name: string; actor_role: 'admin' | 'operator' | 'review_manager' | 'viewer'; name: string; role: string }
export type OperatorAccount = { operator_id: string; display_name: string; role: string; status: string; created_at: string; last_used_at: string; access_token?: string; access_path?: string }
export type RuntimeCapabilities = { actor_role: string; feishu_mode: 'disabled' | 'lark_cli'; feishu_available: boolean; feishu_reasons: string[]; review_remote_actions: boolean; reviewer_search: boolean; reviewer_search_reason: string; review_local_actions: boolean; model_calls: boolean; source_uploads: boolean }
export type Plan = { plan_id: string; stage: string; object_type: string; state: string; business_state?: string; source: string; chapter: string; object_count: number; batch_count: number; completed_batches: number; created_at: string; last_pull_at?: string; last_pull_result?: PullResult }
export type Dashboard = { counts: Record<string, number>; review_statuses: Record<string, number>; stages: Stage[]; plans: Plan[]; evidence_scopes: EvidenceScope[]; guidance?: WorkflowGuidance; readiness?: { scope: { source: string; chapter: string; chapter_id: string }; stages: StageReadiness[]; next_action: Partial<StageReadiness> }; generation_status?: { batch_count: number; source_count: number; latest_batch: { batch_id?: string; batch_name?: string; source_scope?: string; status?: string; imported_at?: string }; corpus_split?: { current: boolean; corpus_segment?: number; actual_count?: number; completed_at?: string }; relation?: { current: boolean; legacy?: boolean; existing?: number; relation?: number; completed_at?: string; run_id?: string; protected?: number; resettable?: number; can_reset?: boolean } } }
export type EvidenceScope = { scope_id: string; name?: string; target?: { source?: string; chapter?: string }; snapshot_count: number; latest_snapshot_id: string; latest_complete?: boolean; latest_policy_current?: boolean; latest_hash_policy_current?: boolean; candidate_count?: number; assessment_count?: number; package_count?: number; latest_coverage?: Array<{ source: string; chapters: string[]; role: string; required: boolean; record_count: number; status: string }> }
export type Job = { job_id: string; operation: string; state: string; error: string; created_at: string; completed_at: string; result: Record<string, unknown>; events?: Array<{ event_seq: number; level: string; message: string; created_at: string }> }
export type Preview = { preview_token: string; operation: string; result: Record<string, unknown>; impact_count: number; expires_at: string }
export type GuidanceAction = { action: string; label: string; page: string; params: Record<string, string> }
export type JourneyStep = { key: string; label: string; state: string; count: number; blocker?: string; plan_id?: string }
export type WorkflowGuidance = {
  current_step: string
  state: string
  title: string
  summary: string
  blockers: string[]
  primary_action: Partial<GuidanceAction>
  progress: { completed: number; total: number }
  journey: JourneyStep[]
}

export type Contributor = {
  contributor_id: string
  display_name: string
  status: string
  created_at: string
  last_used_at: string
  access_token?: string
  access_path?: string
}

export type SubmissionQuota = {
  daily_files: number
  daily_bytes: number
  total_bytes: number
  daily_file_limit: number
  daily_byte_limit: number
  total_byte_limit: number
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
  upload_session_id: string
  asset_id: string
  source_work_id: string
  source_version_id: string
  inferred_metadata: Record<string, string | boolean>
  metadata_confirmed_at: string
  metadata_confirmed_by: string
  duplicate_of: string
  supersedes_submission_id: string
  parser_name: string
  parser_version: string
}

export type SystemConfiguration = {
  app_version: string
  instance_config_path: string
  current: {
    database_home: string
    control_db: string
    control_db_exists: boolean
    control_db_bytes: number
    database_writable: boolean
    database_check: { valid: boolean; free_bytes: number; warnings: string[]; errors: string[] }
    feishu_mode: 'disabled' | 'lark_cli'
    feishu_config_path: string
    feishu_check: { valid: boolean; configured_tables: string[]; warnings: string[]; errors: string[] }
  }
  next_start: {
    database_home: string
    feishu_mode: 'disabled' | 'lark_cli'
    feishu_config_path: string
    configured: boolean
    recent_databases: string[]
  }
  recommended_backup_root: string
  lark_cli: {
    installed: boolean
    authenticated: boolean
    identity: string
    user_name: string
    status: string
    missing_scopes: string[]
  }
  principles: {
    database_switch_requires_restart: boolean
    business_data_local_only: boolean
    feishu_review_only: boolean
    secrets_stored_by_platform: boolean
  }
}
