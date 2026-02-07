import numpy as np
import pandas as pd

np.random.seed(42)

n = 1000

df = pd.DataFrame({
    "customer_id": range(1000, 1000 + n),
    "age": np.random.randint(18, 80, n),
    "gender": np.random.choice(["Male", "Female"], n),
    "tenure_months": np.random.randint(1, 72, n),
    "monthly_charges": np.round(np.random.uniform(30, 120, n), 2),
    "contract_type": np.random.choice(
        ["Month-to-month", "One year", "Two year"], n, p=[0.6, 0.25, 0.15]
    ),
    "internet_service": np.random.choice(
        ["DSL", "Fiber optic", "None"], n, p=[0.4, 0.5, 0.1]
    ),
    "payment_method": np.random.choice(
        ["Electronic check", "Credit card", "Debit card", "Bank transfer"], n
    ),
    "support_tickets": np.random.poisson(1.5, n),
})
df.to_csv(r"C:\agent\data1.csv", index=False)

# churn logic (not random noise)
df["churn"] = (
    (df["contract_type"] == "Month-to-month").astype(int)
    + (df["support_tickets"] > 2).astype(int)
    + (df["monthly_charges"] > 85).astype(int)
    + (df["tenure_months"] < 12).astype(int)
)

df["churn"] = (df["churn"] >= 2).astype(int)

df["total_charges"] = np.round(
    df["monthly_charges"] * df["tenure_months"], 2
)

df.to_csv("data1.csv", index=False)

print("Generated data1.csv with", len(df), "rows")