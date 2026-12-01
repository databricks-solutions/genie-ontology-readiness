import {
  DataTable,
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from '@databricks/appkit-ui/react';

const TABLE_FQN = 'fins_canada_catalog.dummy.hello_world_customers';

export default function App() {
  return (
    <div className="min-h-screen bg-background flex flex-col">
      <header className="border-b px-4 md:px-6 py-4">
        <h1 className="text-3xl font-bold text-foreground">Hello World</h1>
        <p className="text-sm text-muted-foreground mt-1">
          A minimal Databricks App reading a single Unity Catalog table.
        </p>
      </header>

      <main className="flex-1 p-4 md:p-6">
        <Card className="shadow-lg max-w-5xl mx-auto">
          <CardHeader>
            <CardTitle>Customers</CardTitle>
            <p className="text-sm text-muted-foreground">
              Source table: <code className="font-mono">{TABLE_FQN}</code>
            </p>
          </CardHeader>
          <CardContent>
            <DataTable
              queryKey="customers"
              parameters={{}}
              filterColumn="customer_name"
              filterPlaceholder="Filter by customer name..."
              pageSize={10}
              pageSizeOptions={[10, 25, 50, 100]}
              ariaLabel="Hello World customers table"
            />
          </CardContent>
        </Card>
      </main>
    </div>
  );
}
