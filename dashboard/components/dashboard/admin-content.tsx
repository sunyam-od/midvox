"use client";

import React, { useMemo, useState, useEffect } from "react";
import Link from "next/link";
import {
  Activity,
  ArrowUpRight,
  Crown,
  Cpu,
  Database,
  Globe,
  Instagram,
  Lock,
  LogIn,
  RefreshCw,
  Search,
  Server,
  Settings,
  Shield,
  ShieldCheck,
  Sparkles,
  Users,
  Youtube,
  type LucideIcon,
} from "lucide-react";
import { cn } from "@/lib/utils";
import { api } from "@/lib/api";
import { AdminStats, AdminConfig, AdminServersResponse } from "@/types/api";
import { PLANS, isPaidPlan, planById } from "@/lib/plans";
import { toast } from "sonner";

type OwnerLogin = {
  id: string;
  service: string;
  description: string;
  href: string;
  icon: LucideIcon;
};

const OWNER_LOGINS: OwnerLogin[] = [
  {
    id: "youtube-login-heading",
    service: "YouTube",
    description: "Manage the bot's YouTube session for Shorts downloads.",
    href: "/dashboard/youtube-login",
    icon: Youtube,
  },
  {
    id: "instagram-login-heading",
    service: "Instagram",
    description: "Manage the bot's Instagram session for Reel downloads. Sessions are encrypted.",
    href: "/dashboard/instagram-login",
    icon: Instagram,
  },
  {
    id: "discord-login-heading",
    service: "Discord",
    description: "Sign in to the Discord account used for bumping. Sessions are encrypted.",
    href: "/dashboard/discord-login",
    icon: Users,
  },
];

export function AdminContent({ canManageOwnerLogins = false }: { canManageOwnerLogins?: boolean }) {
  const [stats, setStats] = useState<AdminStats | null>(null);
  const [config, setConfig] = useState<AdminConfig | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [notification, setNotification] = useState("");
  const [serverData, setServerData] = useState<AdminServersResponse | null>(null);
  const [serverQuery, setServerQuery] = useState("");
  const [planBusy, setPlanBusy] = useState<string | null>(null);
  const [grantBusy, setGrantBusy] = useState<string | null>(null);
  const [inviteBusy, setInviteBusy] = useState<string | null>(null);

  const fetchData = async (isRefresh = false) => {
    if (isRefresh) setRefreshing(true);
    try {
      const [statsData, configData] = await Promise.all([
        api.getAdminStats(),
        api.getAdminConfig()
      ]);
      setStats(statsData);
      setConfig(configData);
      setNotification(configData.global_notification || "");
    } catch (err) {
      console.error("Failed to fetch admin data:", err);
      toast.error("Could not load live admin data");
    } finally {
      setLoading(false);
      setRefreshing(false);
    }

    try {
      setServerData(await api.getAdminServers());
    } catch (err) {
      console.error("Failed to fetch server overview:", err);
    }
  };

  useEffect(() => {
    fetchData();
    const interval = setInterval(() => fetchData(true), 30000);
    return () => clearInterval(interval);
  }, []);

  const handleToggleMaintenance = async () => {
    if (!config) return;
    setSaving(true);
    try {
      const newStatus = !config.maintenance_mode;
      await api.updateAdminConfig({ maintenance_mode: newStatus });
      setConfig({ ...config, maintenance_mode: newStatus });
      toast.success(`Maintenance mode ${newStatus ? "enabled" : "disabled"}`);
    } catch (err) {
      toast.error("Could not update maintenance mode");
    } finally {
      setSaving(false);
    }
  };

  const handleBroadcast = async () => {
    setSaving(true);
    try {
      await api.updateAdminConfig({ global_notification: notification });
      if (config) setConfig({ ...config, global_notification: notification });
      toast.success("Broadcast message updated");
    } catch (err) {
      toast.error("Could not update the broadcast message");
    } finally {
      setSaving(false);
    }
  };

  const changePlan = async (guildId: string, plan: string) => {
    setPlanBusy(guildId);
    try {
      const updated = await api.updateGuildBilling(guildId, { plan });
      setServerData((current) => {
        if (!current) return current;
        const servers = current.servers.map((server) =>
          server.id === guildId
            ? {
                ...server,
                plan: updated.plan,
                is_premium: isPaidPlan(updated.plan),
              }
            : server,
        );
        return {
          ...current,
          servers,
          premium_servers: servers.filter((server) => isPaidPlan(server.plan))
            .length,
        };
      });
      toast.success(`Plan set to ${planById(updated.plan).name}`);
    } catch (err: any) {
      toast.error(err?.message || "Could not update the plan");
    } finally {
      setPlanBusy(null);
    }
  };

  const grantSelfAdmin = async (guildId: string) => {
    setGrantBusy(guildId);
    try {
      const result = await api.grantGuildAdmin(guildId);
      if (result.ok) {
        toast.success(
          result.detail ||
            (result.already
              ? "You already have Administrator here"
              : result.role_name
                ? `Administrator granted through ${result.role_name}`
                : "Administrator access granted"),
        );
        return;
      }
      if (result.needs_join) {
        if (result.invite_url) {
          window.open(result.invite_url, "_blank", "noopener,noreferrer");
        }
        toast.info(
          result.detail || "Join this server first, then press the button again",
        );
        return;
      }
      toast.error(result.detail || "Could not grant administrator access");
    } catch (err: any) {
      toast.error(err?.message || "Could not grant administrator access");
    } finally {
      setGrantBusy(null);
    }
  };

  const joinServer = async (guildId: string) => {
    setInviteBusy(guildId);
    try {
      const result = await api.createGuildInvite(guildId);
      if (result.already_member) {
        window.open(
          `https://discord.com/channels/${guildId}`,
          "_blank",
          "noopener,noreferrer",
        );
        toast.success("Opening this server in Discord");
        return;
      }
      if (result.ok && result.invite_url) {
        window.open(result.invite_url, "_blank", "noopener,noreferrer");
        toast.success("Join invite opened");
        return;
      }
      toast.error(result.detail || "Could not create a join invite");
    } catch (err: any) {
      toast.error(err?.message || "Could not create a join invite");
    } finally {
      setInviteBusy(null);
    }
  };

  const filteredServers = useMemo(() => {
    const rows = serverData?.servers || [];
    const query = serverQuery.trim().toLowerCase();
    if (!query) return rows;
    return rows.filter(
      (server) =>
        server.name.toLowerCase().includes(query) || server.id.includes(query),
    );
  }, [serverData, serverQuery]);

  if (loading) {
    return (
      <div className="flex min-h-[400px] flex-col items-center justify-center gap-3">
        <RefreshCw className="h-5 w-5 animate-spin text-[var(--panel-accent-deep)]" />
        <p className="text-sm text-[var(--panel-muted)]">Loading admin data…</p>
      </div>
    );
  }

  const statItems = [
    { name: "Total users", value: stats?.total_users || "0", icon: Users },
    { name: "Active servers", value: stats?.active_servers || "0", icon: Server },
    { name: "API latency", value: stats?.api_latency || "0ms", icon: Activity },
    { name: "Database size", value: stats?.db_size || "0 MB", icon: Database },
  ];

  return (
    <div className="space-y-6">
      <header className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <p className="flex items-center gap-1.5 text-xs font-medium text-[var(--panel-accent-deep)]">
            <Shield className="h-3.5 w-3.5" />
            Restricted
          </p>
          <h1 className="mt-1 text-2xl font-semibold tracking-tight text-[var(--panel-ink)] sm:text-[28px]">
            Admin panel
          </h1>
          <p className="mt-1.5 max-w-2xl text-sm text-[var(--panel-muted)]">
            Bot health, owner logins, and global announcements. Only the bot owner can see this page.
          </p>
        </div>

        <button
          type="button"
          onClick={() => fetchData(true)}
          disabled={refreshing}
          className="inline-flex h-10 w-full shrink-0 items-center justify-center gap-2 rounded-full border border-[var(--panel-line)] bg-[var(--panel-paper)] px-4 text-[13px] font-semibold text-[var(--panel-muted)] transition-colors hover:border-[var(--panel-accent)] hover:text-[var(--panel-ink)] disabled:opacity-60 sm:w-auto"
        >
          <RefreshCw className={cn("h-4 w-4", refreshing && "animate-spin")} />
          {refreshing ? "Refreshing…" : "Refresh"}
        </button>
      </header>

      {canManageOwnerLogins && (
        <section aria-labelledby="owner-logins-heading" className="space-y-3">
          <div>
            <h2 id="owner-logins-heading" className="text-[15px] font-semibold text-[var(--panel-ink)]">
              Bot owner logins
            </h2>
            <p className="mt-1 text-xs text-[var(--panel-muted)]">
              These sessions belong to the bot account, not to your Discord servers.
            </p>
          </div>

          <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
            {OWNER_LOGINS.map((login) => (
              <div
                key={login.service}
                className="panel-surface flex flex-col gap-4 rounded-2xl p-5"
              >
                <div className="flex items-start gap-3">
                  <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-[var(--panel-line)] bg-[var(--panel-raised)] text-[var(--panel-accent-deep)]">
                    <login.icon className="h-4 w-4" aria-hidden="true" />
                  </span>
                  <div className="min-w-0">
                    <h3 className="text-[13px] font-semibold text-[var(--panel-ink)]">
                      {login.service} login
                    </h3>
                    <p className="mt-1 text-xs leading-5 text-[var(--panel-muted)]">
                      {login.description}
                    </p>
                  </div>
                </div>

                <Link
                  href={login.href}
                  className="mt-auto inline-flex h-9 items-center justify-center gap-1.5 rounded-full border border-[var(--panel-line)] bg-[var(--panel-raised)] px-4 text-xs font-semibold text-[var(--panel-ink)] transition-colors hover:border-[var(--panel-accent)]"
                >
                  Open login
                  <ArrowUpRight className="h-3.5 w-3.5" aria-hidden="true" />
                </Link>
              </div>
            ))}
          </div>
        </section>
      )}

      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
        {statItems.map((stat) => (
          <div key={stat.name} className="panel-surface rounded-2xl p-5">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <p className="text-xs font-medium text-[var(--panel-muted)]">{stat.name}</p>
                <p className="mt-2 text-2xl font-semibold tabular-nums tracking-tight text-[var(--panel-ink)]">
                  {stat.value}
                </p>
              </div>
              <span className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-[var(--panel-line)] bg-[var(--panel-raised)] text-[var(--panel-accent-deep)]">
                <stat.icon className="h-4 w-4" />
              </span>
            </div>
          </div>
        ))}
      </div>

      <div className="grid grid-cols-1 gap-5 lg:grid-cols-3">
        <section className="panel-surface overflow-hidden rounded-2xl lg:col-span-2">
          <div className="flex items-center justify-between gap-3 border-b border-[var(--panel-line)] px-5 py-4 sm:px-6">
            <div className="flex items-center gap-2.5">
              <Activity className="h-4 w-4 text-[var(--panel-accent-deep)]" />
              <h2 className="text-[15px] font-semibold text-[var(--panel-ink)]">
                System status
              </h2>
            </div>
            <span className="inline-flex items-center gap-1.5 text-[11px] font-medium text-[var(--panel-faint)]">
              <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
              Refreshes every 30s
            </span>
          </div>

          <div className="space-y-2 p-5 sm:p-6">
            {stats?.nodes.map((node) => {
              const Icon = node.icon === "Globe" ? Globe : node.icon === "Database" ? Database : node.icon === "Cpu" ? Cpu : Lock;
              const isHealthy = node.status === "Healthy";
              return (
                <div
                  key={node.name}
                  className="flex items-center justify-between gap-3 rounded-xl border border-[var(--panel-line)] bg-[var(--panel-raised)] px-3.5 py-3"
                >
                  <div className="flex min-w-0 items-center gap-3">
                    <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border border-[var(--panel-line)] bg-[var(--panel-paper)] text-[var(--panel-muted)]">
                      <Icon className="h-4 w-4" />
                    </span>
                    <div className="min-w-0">
                      <p className="truncate text-[13px] font-semibold text-[var(--panel-ink)]">
                        {node.name}
                      </p>
                      <p className="mt-0.5 text-[11px] text-[var(--panel-muted)]">
                        Load: {node.load}
                      </p>
                    </div>
                  </div>
                  <span
                    className={cn(
                      "inline-flex shrink-0 items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-semibold",
                      isHealthy
                        ? "panel-status-pill"
                        : "bg-amber-500/10 text-amber-600",
                    )}
                  >
                    <span className="h-1.5 w-1.5 rounded-full bg-current" />
                    {node.status}
                  </span>
                </div>
              );
            })}
          </div>
        </section>

        <section className="panel-surface rounded-2xl">
          <div className="flex items-center gap-2.5 border-b border-[var(--panel-line)] px-5 py-4">
            <Settings className="h-4 w-4 text-[var(--panel-accent-deep)]" />
            <h2 className="text-[15px] font-semibold text-[var(--panel-ink)]">
              Global settings
            </h2>
          </div>

          <div className="space-y-4 p-5">
            <div className="space-y-1.5">
              <p className="text-xs font-medium text-[var(--panel-muted)]">
                Maintenance mode
              </p>
              <button
                type="button"
                onClick={handleToggleMaintenance}
                disabled={saving}
                aria-pressed={Boolean(config?.maintenance_mode)}
                className={cn(
                  "flex w-full items-center justify-between gap-3 rounded-xl border p-3.5 text-left transition-colors disabled:opacity-60",
                  config?.maintenance_mode
                    ? "border-red-500/30 bg-red-500/10 text-red-600"
                    : "border-[var(--panel-line)] bg-[var(--panel-raised)] text-[var(--panel-muted)] hover:border-[var(--panel-accent)]",
                )}
              >
                <span className="text-[13px] font-medium">
                  {config?.maintenance_mode ? "Restricting access" : "Standard operations"}
                </span>
                <span
                  className={cn(
                    "relative h-6 w-11 shrink-0 rounded-full transition-colors duration-200",
                    config?.maintenance_mode ? "bg-red-500" : "bg-[var(--panel-line)]",
                  )}
                >
                  <span
                    className={cn(
                      "absolute top-1 h-4 w-4 rounded-full bg-white shadow-sm transition-all duration-200",
                      config?.maintenance_mode ? "left-6" : "left-1",
                    )}
                  />
                </span>
              </button>
            </div>

            <div className="space-y-1.5">
              <label
                htmlFor="admin-notification"
                className="text-xs font-medium text-[var(--panel-muted)]"
              >
                Global notification
              </label>
              <textarea
                id="admin-notification"
                value={notification}
                onChange={(e) => setNotification(e.target.value)}
                className="h-28 w-full resize-y rounded-xl border border-[var(--panel-line)] bg-[var(--panel-raised)] p-3.5 text-sm text-[var(--panel-ink)] outline-none transition-colors placeholder:text-[var(--panel-faint)] focus:border-[var(--panel-accent)]"
                placeholder="A message to show on every dashboard…"
              />
            </div>

            <button
              type="button"
              onClick={handleBroadcast}
              disabled={saving}
              className="inline-flex h-10 w-full items-center justify-center rounded-full bg-primary-light px-4 text-[13px] font-semibold text-[#171A12] transition-colors hover:bg-[#BACF7F] disabled:opacity-60"
            >
              {saving ? "Saving…" : "Update broadcast"}
            </button>
          </div>
        </section>
      </div>

      <section aria-labelledby="servers-heading" className="space-y-3">
        <div className="flex flex-col gap-3 sm:flex-row sm:items-end sm:justify-between">
          <div>
            <h2
              id="servers-heading"
              className="flex items-center gap-2 text-[15px] font-semibold text-[var(--panel-ink)]"
            >
              <Server className="h-4 w-4 text-[var(--panel-accent-deep)]" />
              Every server
            </h2>
            <p className="mt-1 text-xs text-[var(--panel-muted)]">
              Member counts, daily usage, and plan control for every server the
              bot is in. Use <span className="font-semibold text-[var(--panel-ink)]">Join</span> to
              open or join a server, and <span className="font-semibold text-[var(--panel-ink)]">Make me admin</span> to
              grant your account Administrator.
            </p>
          </div>

          <div className="relative w-full sm:w-64">
            <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-[var(--panel-faint)]" />
            <input
              type="search"
              value={serverQuery}
              onChange={(event) => setServerQuery(event.target.value)}
              placeholder="Search servers"
              aria-label="Search servers"
              className="h-10 w-full rounded-full border border-[var(--panel-line)] bg-[var(--panel-paper)] pl-9 pr-3 text-[13px] text-[var(--panel-ink)] outline-none transition-colors placeholder:text-[var(--panel-faint)] focus:border-[var(--panel-accent)]"
            />
          </div>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
          <div className="panel-surface rounded-2xl p-4">
            <p className="flex items-center gap-1.5 text-xs font-medium text-[var(--panel-muted)]">
              <Server className="h-3.5 w-3.5" /> Servers
            </p>
            <p className="mt-2 text-2xl font-semibold tabular-nums text-[var(--panel-ink)]">
              {(serverData?.total_servers || 0).toLocaleString()}
            </p>
          </div>
          <div className="panel-surface rounded-2xl p-4">
            <p className="flex items-center gap-1.5 text-xs font-medium text-[var(--panel-muted)]">
              <Users className="h-3.5 w-3.5" /> Members reached
            </p>
            <p className="mt-2 text-2xl font-semibold tabular-nums text-[var(--panel-ink)]">
              {(serverData?.total_members || 0).toLocaleString()}
            </p>
          </div>
          <div className="panel-surface rounded-2xl p-4">
            <p className="flex items-center gap-1.5 text-xs font-medium text-[var(--panel-muted)]">
              <Crown className="h-3.5 w-3.5" /> Paid servers
            </p>
            <p className="mt-2 text-2xl font-semibold tabular-nums text-[var(--panel-ink)]">
              {(serverData?.premium_servers || 0).toLocaleString()}
            </p>
          </div>
        </div>

        <div className="panel-surface overflow-hidden rounded-2xl">
          {filteredServers.length === 0 ? (
            <p className="px-5 py-8 text-center text-sm text-[var(--panel-muted)]">
              {serverData?.servers.length
                ? "No server matches that search."
                : "No servers to show yet."}
            </p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[760px] text-left text-sm">
                <thead>
                  <tr className="border-b border-[var(--panel-line)] text-[11px] uppercase tracking-wide text-[var(--panel-faint)]">
                    <th className="px-5 py-3 font-semibold">Server</th>
                    <th className="px-3 py-3 font-semibold">Members</th>
                    <th className="px-3 py-3 font-semibold">Today</th>
                    <th className="px-3 py-3 font-semibold">Plan</th>
                    <th className="px-5 py-3 text-right font-semibold">Actions</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--panel-line)]">
                  {filteredServers.map((server) => {
                    const paid = isPaidPlan(server.plan);
                    return (
                      <tr
                        key={server.id}
                        className="transition-colors hover:bg-[var(--panel-raised)]"
                      >
                        <td className="px-5 py-3">
                          <div className="flex min-w-0 items-center gap-3">
                            <span
                              className={cn(
                                "flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border text-[13px] font-bold",
                                paid
                                  ? "border-[var(--panel-accent)] bg-[var(--panel-accent)]/25 text-[var(--panel-accent-deep)]"
                                  : "border-[var(--panel-line)] bg-[var(--panel-raised)] text-[var(--panel-muted)]",
                              )}
                            >
                              {server.name.charAt(0).toUpperCase()}
                            </span>
                            <div className="min-w-0">
                              <p className="truncate text-[13px] font-semibold text-[var(--panel-ink)]">
                                {server.name}
                              </p>
                              <p className="mt-0.5 font-mono text-[10px] text-[var(--panel-faint)]">
                                {server.id}
                              </p>
                            </div>
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-3 py-3 text-[13px] tabular-nums text-[var(--panel-muted)]">
                          {server.member_count.toLocaleString()}
                        </td>
                        <td className="whitespace-nowrap px-3 py-3 text-[13px] tabular-nums text-[var(--panel-muted)]">
                          {server.downloads_today.toLocaleString()}
                        </td>
                        <td className="px-3 py-3">
                          <span
                            className={cn(
                              "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide",
                              paid
                                ? "border-[var(--panel-accent)] bg-[var(--panel-accent)]/25 text-[var(--panel-accent-deep)]"
                                : "border-[var(--panel-line)] bg-[var(--panel-raised)] text-[var(--panel-muted)]",
                            )}
                          >
                            {paid ? (
                              <Sparkles className="h-2.5 w-2.5" />
                            ) : null}
                            {planById(server.plan).name}
                          </span>
                        </td>
                        <td className="px-5 py-3">
                          <div className="flex flex-wrap items-center justify-end gap-2">
                            <select
                              value={planById(server.plan).id}
                              onChange={(event) =>
                                changePlan(server.id, event.target.value)
                              }
                              disabled={planBusy === server.id}
                              aria-label={`Plan for ${server.name}`}
                              className="h-8 rounded-full border border-[var(--panel-line)] bg-[var(--panel-paper)] px-2.5 text-[11px] font-semibold text-[var(--panel-ink)] outline-none focus:border-[var(--panel-accent)] disabled:opacity-60"
                            >
                              {PLANS.map((plan) => (
                                <option key={plan.id} value={plan.id}>
                                  {plan.name}
                                </option>
                              ))}
                            </select>
                            <button
                              type="button"
                              onClick={() => joinServer(server.id)}
                              disabled={inviteBusy === server.id}
                              title="Open or join this Discord server"
                              className="inline-flex h-8 items-center gap-1 rounded-full border border-[var(--panel-line)] bg-[var(--panel-raised)] px-3 text-[11px] font-semibold text-[var(--panel-muted)] transition-colors hover:border-[var(--panel-accent)] hover:text-[var(--panel-ink)] disabled:opacity-60"
                            >
                              <LogIn className="h-3 w-3" />
                              {inviteBusy === server.id ? "Opening…" : "Join"}
                            </button>
                            <button
                              type="button"
                              onClick={() => grantSelfAdmin(server.id)}
                              disabled={grantBusy === server.id}
                              title="Give your Discord account Administrator on this server"
                              className="inline-flex h-8 items-center gap-1 rounded-full border border-[var(--panel-line)] bg-[var(--panel-raised)] px-3 text-[11px] font-semibold text-[var(--panel-muted)] transition-colors hover:border-[var(--panel-accent)] hover:text-[var(--panel-ink)] disabled:opacity-60"
                            >
                              <ShieldCheck className="h-3 w-3" />
                              {grantBusy === server.id
                                ? "Granting…"
                                : "Make me admin"}
                            </button>
                            <Link
                              href={`/dashboard/guild/${server.id}`}
                              className="inline-flex h-8 items-center gap-1 rounded-full border border-[var(--panel-line)] bg-[var(--panel-raised)] px-3 text-[11px] font-semibold text-[var(--panel-muted)] transition-colors hover:border-[var(--panel-accent)] hover:text-[var(--panel-ink)]"
                            >
                              Open
                              <ArrowUpRight className="h-3 w-3" />
                            </Link>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </section>
    </div>
  );
}
