export interface Me {
  user_id: string;
  roles: string[];
  approver: boolean;
  allowed_states: string[] | null;
  allowed_products: string[] | null;
  fraud_cases: string[];
  permission_version: number;
}

export interface Chip {
  kind: "metric" | "period" | "filter" | "snapshot" | "grouping" | string;
  label: string;
  removable: boolean;
  dimension?: string;
  op?: string;
  values?: string[];
}

export interface ChartSpec {
  type: "kpi" | "bar" | "line" | "pie" | "table" | string;
  x?: string | null;
  y?: string | null;
  series?: string | null;
  note?: string | null;
}

export interface Evidence {
  query_ids: string[];
  metric_id?: string | null;
  metric_version?: string | null;
  snapshot_id?: string | null;
  data_through?: string | null;
  filters?: { dimension: string; op: string; values: string[] }[];
  llm_calls?: number;
  est_inference_usd?: string;
}

export interface Answer {
  text: string;
  route: "certified" | "exploratory" | "diagnostic" | "historical" | string;
  certified: boolean;
  rows: Record<string, unknown>[];
  chart?: ChartSpec | null;
  notes: string[];
  active_context: Chip[];
  evidence?: Evidence | null;
  result_id?: string | null;
  conversation_version?: number;
}

export interface Clarification {
  question: string;
  options: string[];
  kind?: string;
}

export interface Failure {
  code: string;
  message: string;
}

export type RunStatus = "accepted" | "running" | "succeeded" | "failed" | "cancelled" | "clarification" | string;

export interface Run {
  run_id: string;
  status: RunStatus;
  result: (Answer & Partial<Clarification> & Partial<Failure>) | null;
  last_event_id: number;
}

export interface ReportItem {
  report_id: string;
  title: string;
  state: "draft" | "approved" | "rejected" | "expired";
  relation: "mine" | "to_review" | "decided";
  created_at: string;
  requested_by_me: boolean;
  approver: string | null;
}
