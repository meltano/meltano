import { useState } from 'react';

const ctx = require.context(
  '@site/docs/reference/cloud/api/resources',
  true,
  /^\.\/_snippets\/.*\.md$/,
);

// Example response bodies can be very large (some API reference pages exceeded
// the 2 MB crawl limit), so they are collapsed and only rendered when opened.
const LazyDetails = ({ summary, children }) => {
  const [open, setOpen] = useState(false);

  return (
    <details
      className="snippet-details"
      onToggle={(e) => setOpen(e.currentTarget.open)}
    >
      <summary>{summary}</summary>
      {open && children}
    </details>
  );
};

const Snippet = ({ path }) => {
  const key = `./_snippets/${path}`;

  if (!ctx.keys().includes(key)) {
    console.warn(`Snippet not found: ${key}`);
    return null;
  }

  const { default: Component } = ctx(key);

  if (path.endsWith('response-body.md')) {
    return (
      <LazyDetails summary="Example response body">
        <Component />
      </LazyDetails>
    );
  }

  return <Component />;
};

export default Snippet;
