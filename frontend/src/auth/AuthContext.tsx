import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from "react";
import { api, setToken, setUnauthorizedHandler } from "../api/client";
import type { Me } from "../api/types";

interface AuthState {
  me: Me | null;
  signIn: (username: string) => Promise<void>;
  signOut: () => void;
  expired: boolean;
}

const Ctx = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [expired, setExpired] = useState(false);

  const signOut = useCallback(() => {
    setToken(null);
    setMe(null);
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setMe(null);
      setExpired(true);
    });
    return () => setUnauthorizedHandler(null);
  }, []);

  const signIn = useCallback(async (username: string) => {
    const token = await api.demoLogin(username);
    setToken(token);
    try {
      setMe(await api.me()); // display context only; the server re-checks every request
      setExpired(false);
    } catch (e) {
      setToken(null);
      throw e;
    }
  }, []);

  return <Ctx.Provider value={{ me, signIn, signOut, expired }}>{children}</Ctx.Provider>;
}

export function useAuth(): AuthState {
  const v = useContext(Ctx);
  if (!v) throw new Error("useAuth outside AuthProvider");
  return v;
}
