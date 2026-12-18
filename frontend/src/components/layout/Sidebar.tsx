import {
  LayoutDashboard,
  Package,
  ShoppingCart,
  Users,
  Warehouse,
  CreditCard,
  RotateCcw,
  Settings,
  Store,
} from 'lucide-react'

import { NavLink } from 'react-router'

const navigation = [
  { name: 'Dashboard', path: '/dashboard', icon: LayoutDashboard },
  { name: 'Products', path: '/products', icon: Package },
  { name: 'Orders', path: '/orders', icon: ShoppingCart },
  { name: 'Customers', path: '/customers', icon: Users },
  { name: 'Inventory', path: '/inventory', icon: Warehouse },
  { name: 'Payments', path: '/payments', icon: CreditCard },
  { name: 'Returns', path: '/returns', icon: RotateCcw },
]

function Sidebar() {
  return (
    <aside className="flex h-screen w-64 flex-col bg-slate-950 text-white">

      {/* Brand */}
      <div className="flex h-16 items-center gap-3 border-b border-slate-800 px-6">
        <Store size={26} className="text-indigo-400" />

        <span className="text-lg font-semibold tracking-wide">
          Commerce
        </span>
      </div>

      {/* Business selector */}
      <div className="border-b border-slate-800 p-4">
        <p className="mb-2 text-xs font-medium uppercase tracking-wider text-slate-500">
          Current business
        </p>

        <button className="flex w-full items-center justify-between rounded-lg bg-slate-800 px-3 py-2 text-sm hover:bg-slate-700">
          GreenLeaf Nursery
          <Store size={16} className="text-slate-400" />
        </button>
      </div>

      {/* Navigation */}
      <nav className="flex-1 space-y-1 overflow-y-auto p-4">
        <p className="mb-3 px-3 text-xs font-medium uppercase tracking-wider text-slate-500">
          Workspace
        </p>

        {navigation.map((item) => {
          const Icon = item.icon

          return (
            <NavLink
              key={item.path}
              to={item.path}
              className={({ isActive }) =>
                `flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm transition-colors ${
                  isActive
                    ? 'bg-indigo-600 text-white'
                    : 'text-slate-400 hover:bg-slate-800 hover:text-white'
                }`
              }
            >
              <Icon size={19} />
              {item.name}
            </NavLink>
          )
        })}
      </nav>

      {/* Settings */}
      <div className="border-t border-slate-800 p-4">
        <NavLink
          to="/settings"
          className="flex items-center gap-3 rounded-lg px-3 py-2.5 text-sm text-slate-400 hover:bg-slate-800 hover:text-white"
        >
          <Settings size={19} />
          Settings
        </NavLink>
      </div>

    </aside>
  )
}

export default Sidebar