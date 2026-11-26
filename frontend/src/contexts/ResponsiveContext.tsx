import { createContext, useContext, useState, type ReactNode } from 'react';

interface ResponsiveContextValue {
  mobileSidebarOpen: boolean;
  setMobileSidebarOpen: (open: boolean) => void;
}

const ResponsiveContext = createContext<ResponsiveContextValue>({
  mobileSidebarOpen: false,
  setMobileSidebarOpen: () => {},
});

export function ResponsiveProvider({ children }: { children: ReactNode }) {
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  return (
    <ResponsiveContext.Provider value={{ mobileSidebarOpen, setMobileSidebarOpen }}>
      {children}
    </ResponsiveContext.Provider>
  );
}

export function useResponsiveContext() {
  return useContext(ResponsiveContext);
}
