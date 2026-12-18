import {
  IndianRupee,
  ShoppingCart,
  Package,
  Users,
  TrendingUp,
} from 'lucide-react'

const stats = [
  {
    title: 'Total Revenue',
    value: '₹2,45,000',
    change: '+12.5%',
    icon: IndianRupee,
  },
  {
    title: 'Total Orders',
    value: '1,248',
    change: '+8.2%',
    icon: ShoppingCart,
  },
  {
    title: 'Total Products',
    value: '186',
    change: '+4.3%',
    icon: Package,
  },
  {
    title: 'Total Customers',
    value: '856',
    change: '+10.1%',
    icon: Users,
  },
]

function DashboardPage() {
  return (
    <div className="space-y-8">

      {/* Page heading */}
      <div>
        <h2 className="text-2xl font-bold text-slate-900">
          Overview
        </h2>

        <p className="mt-1 text-sm text-slate-500">
          Here's what's happening with your store today.
        </p>
      </div>

      {/* Statistics cards */}
      <div className="grid grid-cols-1 gap-6 sm:grid-cols-2 xl:grid-cols-4">

        {stats.map((stat) => {
          const Icon = stat.icon

          return (
            <div
              key={stat.title}
              className="rounded-xl border border-slate-200 bg-white p-6 shadow-sm"
            >
              <div className="flex items-center justify-between">

                <p className="text-sm font-medium text-slate-500">
                  {stat.title}
                </p>

                <div className="rounded-lg bg-indigo-50 p-2">
                  <Icon size={20} className="text-indigo-600" />
                </div>

              </div>

              <h3 className="mt-4 text-2xl font-bold text-slate-900">
                {stat.value}
              </h3>

              <div className="mt-3 flex items-center gap-2">

                <TrendingUp size={15} className="text-green-600" />

                <span className="text-sm font-medium text-green-600">
                  {stat.change}
                </span>

                <span className="text-xs text-slate-400">
                  vs last month
                </span>

              </div>
            </div>
          )
        })}

      </div>

    </div>
  )
}

export default DashboardPage