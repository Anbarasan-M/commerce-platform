import { Routes, Route, Navigate } from 'react-router'

function LoginPage() {
  return <h1>Login Page</h1>
}

function DashboardPage() {
  return <h1>Commerce Dashboard</h1>
}

function ProductsPage() {
  return <h1>Products Page</h1>
}

function OrdersPage() {
  return <h1>Orders Page</h1>
}

function App() {
  return (
    <Routes>
      <Route path="/" element={<Navigate to="/dashboard" replace />} />
      <Route path="/login" element={<LoginPage />} />
      <Route path="/dashboard" element={<DashboardPage />} />
      <Route path="/products" element={<ProductsPage />} />
      <Route path="/orders" element={<OrdersPage />} />
    </Routes>
  )
}

export default App