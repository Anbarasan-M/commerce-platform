import { Routes, Route, Navigate } from 'react-router'
import DashboardLayout from './layouts/DashboardLayout'

// feature imports 
import DashboardPage from './features/dashboard/DashboardPage'



function LoginPage() {
  return <h1>Login Page</h1>
}

function ProductsPage() {
  return <h1>Products Page</h1>
}

function OrdersPage() {
  return <h1>Orders Page</h1>
}

function CustomersPage() {
  return <h1>Customers Page</h1>
}

function InventoryPage() {
  return <h1>Inventory Page</h1>
}

function PaymentsPage() {
  return <h1>Payments Page</h1>
}

function ReturnsPage() {
  return <h1>Returns Page</h1>
}

function SettingsPage() {
  return <h1>Settings Page</h1>
}

function App() {
  return (
    <Routes>
      <Route path="/" element={<Navigate to="/dashboard" replace />} />

      <Route path="/login" element={<LoginPage />} />

      {/* Dashboard layout */}
      <Route element={<DashboardLayout />}>
        <Route path="/dashboard" element={<DashboardPage />} />
        <Route path="/products" element={<ProductsPage />} />
        <Route path="/orders" element={<OrdersPage />} />
        <Route path="/customers" element={<CustomersPage />} />
        <Route path="/inventory" element={<InventoryPage />} />
        <Route path="/payments" element={<PaymentsPage />} />
        <Route path="/returns" element={<ReturnsPage />} />
        <Route path="/settings" element={<SettingsPage />} />
      </Route>
    </Routes>
  )
}

export default App