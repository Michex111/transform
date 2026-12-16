import { NavLink, Outlet, useLocation } from "react-router-dom";
import { useEffect, useRef, useState } from "react";
import { motion } from "motion/react";
import { DotsThree } from "@phosphor-icons/react";
import { Logo } from "@/components/ui";
import { ProfileMenu } from "@/components/ProfileMenu";
import { AssistantLauncher } from "@/components/assistant/AssistantLauncher";
import { MORE, NAV_GROUPS, PRIMARY } from "@/components/navItems";
import { titleForPath } from "@/lib/documentTitle";
import { PHONE_MENU, SIDEBAR_MENU } from "@/lib/profileMenu";

export function AppShell() {
  const location = useLocation();
  const [moreOpen, setMoreOpen] = useState(false);
  const moreRef = useRef<HTMLDivElement>(null);
  const shellRef = useRef<HTMLDivElement>(null);
  const isAssistant = location.pathname === "/app/assistant";

  // Safari leaves `100dvh` based on the layout viewport when the software
  // keyboard opens. The assistant is a constrained, app-like page, so size its
  // shell from the visual viewport instead and let its transcript absorb the
  // difference. Other pages keep normal document scrolling.
  useEffect(() => {
    if (!isAssistant) return;
    const viewport = window.visualViewport;
    const shell = shellRef.current;
    if (!shell) return;

    const updateHeight = () => {
      shell.style.setProperty(
        "--app-visual-height",
        `${viewport?.height ?? window.innerHeight}px`,
      );
    };

    updateHeight();
    viewport?.addEventListener("resize", updateHeight);
    window.addEventListener("resize", updateHeight);
    return () => {
      viewport?.removeEventListener("resize", updateHeight);
      window.removeEventListener("resize", updateHeight);
      shell.style.removeProperty("--app-visual-height");
    };
  }, [isAssistant]);

  // Close the mobile "More" menu when the route changes.
  useEffect(() => {
    setMoreOpen(false);
  }, [location.pathname]);

  // Name the page in the tab and in the history list. The SPA ships a single
  // `index.html`, so without this every signed-in route kept the marketing title
  // and a tab among many read "Transform — Convert, store, and automate your
  // documents" no matter where you were. A detail page that knows a better name
  // (a workspace's own) sets it after loading and wins, because this only runs
  // when the path changes.
  useEffect(() => {
    document.title = titleForPath(location.pathname);
  }, [location.pathname]);

  // Close when clicking/tapping outside the popover.
  useEffect(() => {
    if (!moreOpen) return;
    function onPointerDown(e: PointerEvent) {
      if (moreRef.current && !moreRef.current.contains(e.target as Node)) {
        setMoreOpen(false);
      }
    }
    document.addEventListener("pointerdown", onPointerDown);
    return () => document.removeEventListener("pointerdown", onPointerDown);
  }, [moreOpen]);

  return (
    <div
      ref={shellRef}
      className={`flex bg-background ${
        isAssistant
          ? "h-[var(--app-visual-height,100dvh)] min-h-0 overflow-hidden"
          : "min-h-dvh"
      }`}
    >
      {/* Desktop sidebar — stays fixed to the viewport while content scrolls.
          `sticky top-0 self-start h-dvh` pins it and prevents it from
          stretching to the height of the (taller) content. */}
      <aside className="sticky top-0 hidden h-dvh w-64 shrink-0 flex-col self-start border-r border-outline bg-surface lg:flex">
        <div className="flex h-16 shrink-0 items-center border-b border-outline px-5">
          <Logo />
        </div>
        <nav className="flex-1 overflow-y-auto p-3" aria-label="Main">
          {NAV_GROUPS.map((group, groupIndex) => (
            <div key={group.label} className={groupIndex > 0 ? "mt-5" : undefined}>
              <p className="px-3 pb-1.5 text-xs font-medium uppercase tracking-wider text-muted">
                {group.label}
              </p>
              <div className="space-y-1">
                {group.items.map(({ to, label, icon: Icon, state }, i) => (
                  <NavLink
                    key={to}
                    to={to}
                    state={state}
                    className={({ isActive }) =>
                      `group relative flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm font-medium transition-colors ${
                        isActive
                          ? "bg-primary-container text-on-primary-container"
                          : "text-muted hover:bg-surface-variant hover:text-on-background"
                      }`
                    }
                  >
                    {({ isActive }) => (
                      <motion.span
                        className="flex w-full items-center gap-3"
                        initial={{ x: -8, opacity: 0 }}
                        animate={{ x: 0, opacity: 1 }}
                        transition={{ delay: 0.05 * i, duration: 0.3 }}
                      >
                        <Icon
                          size={20}
                          weight={isActive ? "fill" : "regular"}
                          className={isActive ? "text-on-primary-container" : ""}
                        />
                        {label}
                      </motion.span>
                    )}
                  </NavLink>
                ))}
              </div>
            </div>
          ))}
        </nav>
        <div className="shrink-0 border-t border-outline p-3">
          {/* The sidebar's menu is deliberately narrow: the rail to the left
              already lists every destination, so the panel offers only what is
              about the account — its settings — plus logout, which no longer
              has its own icon button here. See `SIDEBAR_MENU`. */}
          <ProfileMenu {...SIDEBAR_MENU} align="left" placement="up" showIdentity className="w-full" />
        </div>
      </aside>

      {/* Main content — only this animates between routes */}
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        {/* Phone top bar. The sidebar owns the desktop account affordances at
            `lg`, so this is the only way to reach the account from a phone, and
            it mirrors the public header's sticky/blur treatment so the two
            headers do not read as two different products. The bottom nav below
            is unchanged. */}
        <header className="sticky top-0 z-30 flex h-14 shrink-0 items-center justify-between border-b border-outline bg-background/80 px-4 backdrop-blur lg:hidden">
          <Logo />
          <ProfileMenu {...PHONE_MENU} align="right" placement="down" />
        </header>

        {/* The shared gutter applies to every page. On the assistant route the
            main area is a flex region, so the page receives the exact space left
            after this padding, the phone header, and the bottom navigation. */}
        <main
          className={`min-h-0 flex-1 px-4 py-5 sm:px-6 lg:px-7 ${
            isAssistant ? "flex" : ""
          }`}
        >
          {/* Animate each page in on mount. We deliberately do NOT use
              AnimatePresence mode="wait" here: when SSE job updates or the
              Queue's layout animations re-render the exiting page, the exit
              can get interrupted and mode="wait" never mounts the new page
              (blank screen). Mounting-only animation always renders. */}
          <motion.div
            key={location.pathname}
            initial={{ opacity: 0, y: 10 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.28, ease: [0.22, 1, 0.36, 1] }}
            className={isAssistant ? "min-h-0 min-w-0 flex-1" : undefined}
          >
            <Outlet />
          </motion.div>
        </main>

        {/* Floating Transform AI launcher — mounted here (not on a page) so it
            is present on every authed route. It portals its own fixed elements
            to `document.body`. */}
        <AssistantLauncher />

        {/* Mobile bottom nav — primary 4 always visible; the rest live in a
            "More" popover so every destination stays reachable on small screens.
            `pb-[env(safe-area-inset-bottom)]` keeps the last row clear of the
            iOS home indicator (a no-op where the inset is 0). */}
        <div
          ref={moreRef}
          className="sticky bottom-0 shrink-0 pb-[env(safe-area-inset-bottom)] lg:hidden"
        >
          {moreOpen && (
            <div className="absolute bottom-full right-0 left-0 border-t border-outline bg-surface shadow-lg">
              <nav className="grid grid-cols-2 gap-1 p-3" aria-label="More">
                {MORE.map(({ to, label, icon: Icon, state }) => (
                  <NavLink
                    key={to}
                    to={to}
                    state={state}
                    onClick={() => setMoreOpen(false)}
                    className={({ isActive }) =>
                      `flex items-center gap-3 rounded-lg px-3 py-3 text-sm font-medium ${
                        isActive
                          ? "bg-primary-container text-on-primary-container"
                          : "text-muted hover:bg-surface-variant hover:text-on-background"
                      }`
                    }
                  >
                    <Icon size={20} />
                    {label}
                  </NavLink>
                ))}
              </nav>
            </div>
          )}
          {/* 5 cells for 5 items (4 primary + More). A 4-column track pushed
              "More" onto a second row, doubling the bar's height. */}
          <nav
            className="grid grid-cols-5 border-t border-outline bg-surface"
            aria-label="Mobile"
          >
            {PRIMARY.map(({ to, label, icon: Icon, state }) => (
              <NavLink
                key={to}
                to={to}
                state={state}
                className={({ isActive }) =>
                  `flex flex-col items-center gap-1 py-2.5 text-[11px] font-medium ${
                    isActive ? "text-primary" : "text-muted"
                  }`
                }
              >
                <Icon size={22} />
                {/* Truncate rather than wrap: at 320px a 5-up cell is ~64px,
                    narrower than "Dashboard" at this size. */}
                <span className="w-full truncate text-center">{label}</span>
              </NavLink>
            ))}
            <button
              type="button"
              onClick={() => setMoreOpen((v) => !v)}
              aria-expanded={moreOpen}
              aria-haspopup="menu"
              className="flex flex-col items-center gap-1 py-2.5 text-[11px] font-medium text-muted"
            >
              <DotsThree size={22} />
              <span className="w-full truncate text-center">More</span>
            </button>
          </nav>
        </div>
      </div>
    </div>
  );
}
