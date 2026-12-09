# Razorpay Payment Testing Guide (Postman + Checkout HTML)

End-to-end manual testing guide for creating an order, initiating a Razorpay payment, completing Checkout in the browser, and verifying the payment signature.

---

## Prerequisites

1. **Environment variables** in `backend/.env`:
   - `RAZORPAY_KEY_ID` (test key, e.g. `rzp_test_...`)
   - `RAZORPAY_KEY_SECRET`
2. **Database migrations & seed data**:
   ```powershell
   cd backend
   .\venv\Scripts\alembic.exe upgrade head
   ```
3. **API server running**:
   ```powershell
   .\venv\Scripts\uvicorn.exe app.main:app --reload
   ```
4. **Bearer token** for an `owner`, `admin`, or `staff` user of the business via:
   - `POST http://localhost:8000/auth/login`
   ```json
   {
       "email": "anbu@gmail.com",
       "password": "<your_password>"
   }
   ```

---

## Step 1 — Create an Eligible Order

*(Cart & checkout endpoints do not require a Bearer token; they use `X-Cart-Session`.)*

> **Order eligibility rules:** The order must belong to the business, must **not** be `cancelled`, `shipped`, or `delivered`, must **not** already have `payment_status == "paid"`, and must **not** already have an active payment in `pending`, `initiated`, or `authorized` status.

### 1a. Create Cart
- **Method & URL:** `POST http://localhost:8000/businesses/{business_id}/stores/{store_id}/carts`
- **Body:** None
- Save `session_id` from the response.

### 1b. Add Item to Cart
- **Method & URL:** `POST http://localhost:8000/businesses/{business_id}/stores/{store_id}/carts/items`
- **Headers:**
  - `X-Cart-Session: <session_id>`
  - `Content-Type: application/json`
- **Body:**
  ```json
  {
      "variant_id": "<VARIANT_ID>",
      "quantity": 1
  }
  ```

### 1c. Checkout Cart
- **Method & URL:** `POST http://localhost:8000/businesses/{business_id}/stores/{store_id}/carts/checkout`
- **Headers:**
  - `X-Cart-Session: <session_id>`
  - `Content-Type: application/json`
- **Body:**
  ```json
  {
      "customer_name": "Anbarasan",
      "customer_email": "anbu@gmail.com",
      "customer_phone": "+919876543210",
      "shipping_address": {
          "address_line_1": "123 Anna Salai",
          "city": "Chennai",
          "state": "Tamil Nadu",
          "postal_code": "600032",
          "country_code": "IN"
      }
  }
  ```
- Save **`id`** from the response as `<ORDER_ID>`.

---

## Step 2 — Create Internal Payment Record

- **Method & URL:** `POST http://localhost:8000/businesses/{business_id}/orders/<ORDER_ID>/payments`
- **Headers:**
  - `Authorization: Bearer <TOKEN>`
  - `Content-Type: application/json`
- **Body:**
  ```json
  {
      "provider": "razorpay"
  }
  ```
- Save **`id`** from the response as `<PAYMENT_ID>` (status starts as `"pending"`).

---

## Step 3 — Create Razorpay Gateway Order

- **Method & URL:** `POST http://localhost:8000/businesses/{business_id}/payments/<PAYMENT_ID>/razorpay-order`
- **Headers:**
  - `Authorization: Bearer <TOKEN>`
- **Body:** None
- Save these fields from the response (payment status moves to `"initiated"`):
  - `razorpay_key_id`
  - `razorpay_order_id`
  - `amount` *(in paise, e.g. `59900` for ₹599.00)*
  - `currency` (`"INR"`)

---

## Steps 4–6 — Open Razorpay Checkout, Pay, & Collect Values

Save the HTML below as `razorpay_test.html`, replace `PASTE_RAZORPAY_KEY_ID`, `amount`, and `PASTE_RAZORPAY_ORDER_ID` with the values from Step 3, and open it in a browser:

```html
<!DOCTYPE html>
<html>
<head>
  <title>Razorpay Test Checkout</title>
  <script src="https://checkout.razorpay.com/v1/checkout.js"></script>
</head>
<body>
  <button id="pay-btn">Pay with Razorpay</button>
  <pre id="output"></pre>

  <script>
    const options = {
      key: "PASTE_RAZORPAY_KEY_ID",
      amount: 59900, // PASTE_AMOUNT_IN_PAISE from Step 3
      currency: "INR",
      name: "Urban Threads",
      order_id: "PASTE_RAZORPAY_ORDER_ID",
      handler: function (response) {
        document.getElementById("output").textContent = JSON.stringify({
          razorpay_payment_id: response.razorpay_payment_id,
          razorpay_order_id: response.razorpay_order_id,
          razorpay_signature: response.razorpay_signature
        }, null, 2);
      }
    };
    document.getElementById("pay-btn").onclick = () => new Razorpay(options).open();
  </script>
</body>
</html>
```

1. Click **Pay with Razorpay**.
2. Complete the test payment (for example, UPI ID `success@razorpay` or Razorpay test cards).
3. Copy the JSON printed on the page containing:
   - `razorpay_payment_id`
   - `razorpay_order_id`
   - `razorpay_signature`

---

## Step 7 — Verify Payment Signature

- **Method & URL:** `POST http://localhost:8000/businesses/{business_id}/payments/<PAYMENT_ID>/verify`
- **Headers:**
  - `Authorization: Bearer <TOKEN>`
  - `Content-Type: application/json`
- **Body:**
  ```json
  {
      "razorpay_payment_id": "<razorpay_payment_id>",
      "razorpay_order_id": "<razorpay_order_id>",
      "razorpay_signature": "<razorpay_signature>"
  }
  ```
- **Expected Response (`200 OK`):**
  ```json
  {
      "message": "Payment verification completed",
      "payment_id": "<PAYMENT_ID>",
      "payment_number": "PAY-...",
      "status": "captured"
  }
  ```
