import { Bell, Search, ChevronDown } from 'lucide-react'

function Header() {
  return (
    <header className="flex h-16 items-center justify-between border-b border-slate-200 bg-white px-8">

      {/* Page information */}
      <div>
        <h1 className="text-lg font-semibold text-slate-800">
          Dashboard
        </h1>
        <p className="text-xs text-slate-500">
          Welcome back to your workspace
        </p>
      </div>

      {/* Right section */}
      <div className="flex items-center gap-6">

        {/* Search */}
        <div className="flex items-center gap-2 rounded-lg border border-slate-200 px-3 py-2">
          <Search size={17} className="text-slate-400" />

          <input
            type="text"
            placeholder="Search..."
            className="w-48 text-sm outline-none placeholder:text-slate-400"
          />
        </div>

        {/* Notifications */}
        <button className="relative text-slate-500 hover:text-slate-800">
          <Bell size={21} />

          <span className="absolute -right-1 -top-1 h-2 w-2 rounded-full bg-red-500" />
        </button>

        {/* User profile */}
        <button className="flex items-center gap-3">
          <div className="flex h-9 w-9 items-center justify-center rounded-full bg-indigo-100 text-sm font-semibold text-indigo-700">
            A
          </div>

          <div className="text-left">
            <p className="text-sm font-medium text-slate-800">
              Admin User
            </p>
            <p className="text-xs text-slate-500">
              Administrator
            </p>
          </div>

          <ChevronDown size={16} className="text-slate-400" />
        </button>

      </div>
    </header>
  )
}

export default Header