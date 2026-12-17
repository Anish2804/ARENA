"use client";

import { useState, useEffect } from "react";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { motion, useScroll, useMotionValueEvent, AnimatePresence } from "framer-motion";
import Image from "next/image";
import { Menu, X } from "lucide-react";

export function Header() {
  const pathname = usePathname();
  const router = useRouter();
  const { scrollY } = useScroll();
  const [hidden, setHidden] = useState(false);
  const [isLoggedIn, setIsLoggedIn] = useState(false);
  const [mobileMenuOpen, setMobileMenuOpen] = useState(false);

  const handleLogout = () => {
    localStorage.removeItem("arena_session");
    setIsLoggedIn(false);
    setMobileMenuOpen(false);
    window.dispatchEvent(new Event("storage"));
    router.push("/login");
  };

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setIsLoggedIn(localStorage.getItem("arena_session") === "active");

    // Listen for storage events (if logged in from another tab or login page)
    const handleStorage = () => setIsLoggedIn(localStorage.getItem("arena_session") === "active");
    window.addEventListener("storage", handleStorage);
    return () => window.removeEventListener("storage", handleStorage);
  }, []);

  useMotionValueEvent(scrollY, "change", (latest) => {
    const previous = scrollY.getPrevious();
    if (latest > 100 && latest > (previous ?? 0)) {
      setHidden(true);
    } else {
      setHidden(false);
    }
  });

  return (
    <motion.header 
      initial={{ y: -100, opacity: 0 }}
      animate={{ y: hidden ? -100 : 0, opacity: hidden ? 0 : 1 }}
      transition={{ type: "spring", stiffness: 100, damping: 20 }}
      className="fixed top-4 left-1/2 -translate-x-1/2 w-[95%] max-w-[1200px] h-[60px] flex items-center justify-between px-6 md:px-8 bg-black/70 backdrop-blur-md rounded-full z-50 shadow-2xl shadow-black/50"
    >
      <div className="w-full flex items-center justify-between">
        {/* Left Logo & Nav */}
        <div className="flex items-center gap-10">
          <Link href="/" className="text-[#ededed] font-semibold text-[15px] tracking-tight hover:opacity-80 transition-opacity flex items-center gap-2">
            <div className="w-8 h-8 relative rounded-full overflow-hidden border border-[#333]">
              <Image src="/ganesha_logo.png" alt="ARENA Logo" fill sizes="32px" className="object-cover" />
            </div>
            ARENA
          </Link>
          {isLoggedIn && (
            <div className="hidden md:flex items-center gap-8 text-[14px] font-medium text-[#888]">
              <Link href="/tasks" className={`hover:text-[#ededed] transition-colors ${pathname.startsWith('/tasks') ? 'text-[#ededed]' : ''}`}>
                Tasks
              </Link>
              <Link href="/agents" className={`hover:text-[#ededed] transition-colors ${pathname.startsWith('/agents') ? 'text-[#ededed]' : ''}`}>
                Agents
              </Link>
              <Link href="/leaderboard" className={`hover:text-[#ededed] transition-colors ${pathname.startsWith('/leaderboard') ? 'text-[#ededed]' : ''}`}>
                Leaderboard
              </Link>
              <Link href="/orchestration" className={`hover:text-[#ededed] transition-colors ${pathname.startsWith('/orchestration') ? 'text-[#ededed]' : ''}`}>
                Orchestration
              </Link>
            </div>
          )}
        </div>

        {/* Right Actions */}
        <div className="flex items-center gap-4 md:gap-6">

          
          {!isLoggedIn ? (
            <>
              <Link href="/login" className="text-[14px] font-medium text-[#888] hover:text-[#ededed] transition-colors hidden sm:block">
                Log in
              </Link>
              <Link href="/login" className="hidden sm:block">
                <button className="relative inline-flex h-9 overflow-hidden rounded-full p-[1px] focus:outline-none focus:ring-2 focus:ring-emerald-400 focus:ring-offset-2 focus:ring-offset-black">
                  <span className="absolute inset-[-1000%] animate-[spin_2s_linear_infinite] bg-[conic-gradient(from_90deg_at_50%_50%,#E2CBFF_0%,#393BB2_50%,#E2CBFF_100%)]" />
                  <span className="inline-flex h-full w-full cursor-pointer items-center justify-center rounded-full bg-black px-4 py-1 text-[13px] font-medium text-white backdrop-blur-3xl transition-colors hover:bg-neutral-900">
                    Get started
                  </span>
                </button>
              </Link>
            </>
          ) : (
            <>
              <button onClick={handleLogout} className="text-[14px] font-medium text-red-400/80 hover:text-red-400 transition-colors hidden sm:block">
                Log out
              </button>
              <div className="hidden sm:flex items-center justify-center w-8 h-8 rounded-full bg-indigo-500/20 border border-indigo-500/30 text-indigo-300 font-medium text-[14px]">
                U
              </div>
            </>
          )}

          {/* Mobile Menu Toggle */}
          <button 
            className="md:hidden p-2 text-white/70 hover:text-white"
            onClick={() => setMobileMenuOpen(!mobileMenuOpen)}
          >
            {mobileMenuOpen ? <X size={20} /> : <Menu size={20} />}
          </button>
        </div>
      </div>

      {/* Mobile Menu Dropdown */}
      <AnimatePresence>
        {mobileMenuOpen && (
          <motion.div
            initial={{ opacity: 0, y: -10 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0, y: -10 }}
            className="absolute top-[70px] left-0 w-full bg-black/90 backdrop-blur-xl border border-white/10 rounded-2xl p-4 flex flex-col gap-4 shadow-2xl"
          >
            {isLoggedIn ? (
              <>
                <Link href="/tasks" onClick={() => setMobileMenuOpen(false)} className={`text-[15px] font-medium p-2 rounded-lg ${pathname.startsWith('/tasks') ? 'bg-white/10 text-white' : 'text-white/60 hover:text-white hover:bg-white/5'}`}>
                  Tasks
                </Link>
                <Link href="/agents" onClick={() => setMobileMenuOpen(false)} className={`text-[15px] font-medium p-2 rounded-lg ${pathname.startsWith('/agents') ? 'bg-white/10 text-white' : 'text-white/60 hover:text-white hover:bg-white/5'}`}>
                  Agents
                </Link>
                <Link href="/leaderboard" onClick={() => setMobileMenuOpen(false)} className={`text-[15px] font-medium p-2 rounded-lg ${pathname.startsWith('/leaderboard') ? 'bg-white/10 text-white' : 'text-white/60 hover:text-white hover:bg-white/5'}`}>
                  Leaderboard
                </Link>
                <Link href="/orchestration" onClick={() => setMobileMenuOpen(false)} className={`text-[15px] font-medium p-2 rounded-lg ${pathname.startsWith('/orchestration') ? 'bg-white/10 text-white' : 'text-white/60 hover:text-white hover:bg-white/5'}`}>
                  Orchestration
                </Link>
                <button onClick={handleLogout} className="text-left text-[15px] font-medium p-2 rounded-lg text-red-400/80 hover:text-red-400 hover:bg-white/5 transition-colors">
                  Log out
                </button>
              </>
            ) : (
              <>
                <Link href="/login" onClick={() => setMobileMenuOpen(false)} className="text-[15px] font-medium p-2 rounded-lg text-white/60 hover:text-white hover:bg-white/5">
                  Log in
                </Link>
                <Link href="/login" onClick={() => setMobileMenuOpen(false)} className="mt-2 text-center p-2 rounded-lg bg-emerald-500/20 text-emerald-300 font-medium hover:bg-emerald-500/30 transition-colors">
                  Get started
                </Link>
              </>
            )}
          </motion.div>
        )}
      </AnimatePresence>
    </motion.header>
  );
}
