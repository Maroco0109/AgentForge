import HarnessSidebar from "@/app/components/harness/HarnessSidebar";

export default function HarnessLayout({ children }: { children: React.ReactNode }) {
  return (
    <div className="flex h-screen">
      <HarnessSidebar />
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">{children}</div>
    </div>
  );
}
