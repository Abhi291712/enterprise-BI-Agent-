import { useState } from "react";
import { friendly } from "../api/client";
import { useAuth } from "./AuthContext";

// Demo identities served by the development IdP. Production replaces this page with an
// IAM Identity Center SSO redirect (OIDC authorization code + PKCE).
export const DEMO_USERS = [
  { username: "cfo", label: "Chief Financial Officer", detail: "All states · approver" },
  { username: "west_rm", label: "West regional manager", detail: "CA, NV, AZ" },
  { username: "ca_rm", label: "California manager", detail: "CA only" },
  { username: "analyst", label: "Finance analyst", detail: "All states · no fraud data" },
  { username: "risk", label: "Risk manager", detail: "Delinquency, fraud · approver" },
  { username: "fraud", label: "Fraud analyst", detail: "Assigned case CASE-1042" },
];

export function LoginPage() {
  const { signIn, expired } = useAuth();
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function go(u: string) {
    setBusy(u);
    setError(null);
    try {
      await signIn(u);
    } catch (e) {
      setError(friendly(e));
    } finally {
      setBusy(null);
    }
  }

  return (
    <main className="login">
      <h1>Bank analytics assistant</h1>
      <p className="muted">Ask questions about certified bank metrics in plain English.</p>
      {expired && <p className="banner warn" role="status">Your session ended. Please sign in again.</p>}
      <p className="banner info">
        Demo sign-in. In production you sign in with your company account (single sign-on), and your team and
        data access come from it.
      </p>
      <ul className="user-grid" aria-label="Demo users">
        {DEMO_USERS.map((u) => (
          <li key={u.username}>
            <button className="user-card" onClick={() => go(u.username)} disabled={busy !== null}>
              <span className="user-label">{u.label}</span>
              <span className="muted small">{u.detail}</span>
              {busy === u.username && <span className="small">Signing in…</span>}
            </button>
          </li>
        ))}
      </ul>
      {error && <p className="banner error" role="alert">{error}</p>}
    </main>
  );
}
