import { useState } from "react";
import { AuthProvider, useAuth } from "./auth/AuthContext";
import { LoginPage } from "./auth/LoginPage";
import { ChatPage } from "./chat/ChatPage";
import { ReportsPage } from "./reports/ReportsPage";

function Shell() {
  const { me, signOut } = useAuth();
  const [tab, setTab] = useState<"chat" | "reports">("chat");
  const [reportsKey, setReportsKey] = useState(0);
  if (!me) return <LoginPage />;
  const scope = me.allowed_states ? me.allowed_states.join(", ") : "All states";
  return (
    <div className="app">
      <header className="top">
        <strong>Bank analytics assistant</strong>
        <nav aria-label="Sections">
          <button className={tab === "chat" ? "tab on" : "tab"} onClick={() => setTab("chat")}>Chat</button>
          <button className={tab === "reports" ? "tab on" : "tab"} onClick={() => setTab("reports")}>Reports</button>
        </nav>
        <span className="who">
          {me.user_id} · {me.roles.join(", ").replace(/_/g, " ")} · {scope}
          <button className="link" onClick={signOut}>Sign out</button>
        </span>
      </header>
      <main>
        <div hidden={tab !== "chat"}><ChatPage me={me} onReportCreated={() => setReportsKey((k) => k + 1)} /></div>
        {tab === "reports" && <ReportsPage key={reportsKey} me={me} />}
      </main>
    </div>
  );
}

export default function App() {
  return (
    <AuthProvider>
      <Shell />
    </AuthProvider>
  );
}
