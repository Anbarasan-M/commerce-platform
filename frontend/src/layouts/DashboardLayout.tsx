import { Outlet } from 'react-router'
import Sidebar from '../components/layout/Sidebar'
import Header from '../components/layout/Header'

function DashboardLayout() {
  return (
    <div className="flex min-h-screen bg-slate-50">

      {/* Sidebar */}
      <Sidebar />

      {/* Main section */}
      <div className="flex min-w-0 flex-1 flex-col">

        {/* Header */}
        <Header />

        {/* Page content */}
        <main className="flex-1 overflow-y-auto p-8">
          <Outlet />
        </main>

      </div>
    </div>
  )
}

export default DashboardLayout