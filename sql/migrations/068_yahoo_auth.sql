-- The league's Yahoo connection: one row, or none.
--
-- Yahoo's fantasy API needs OAuth2, unlike Sleeper's, which needs nothing at
-- all. That means a refresh token, and a refresh token has to outlive the
-- process: Render's filesystem is ephemeral and the app restarts on every
-- deploy, so this goes where everything else that must survive goes. Same
-- reasoning that put the summary retry ladder in a table rather than a dict.
--
-- The access token is stored beside it on purpose. Refreshing needs
-- YAHOO_CLIENT_SECRET, which lives only in Render's environment -- so
-- production refreshes, and anything else with database access reads a live
-- access token and makes read-only calls without ever seeing the secret.
-- Without expires_at here, every caller would have to ask Yahoo whether its
-- token still worked.
--
-- What these tokens are: read access to one Yahoo account's fantasy data.
-- The permission granted is Fantasy Sports read, so they cannot change a
-- roster, make a trade or touch anything outside fantasy. They are still
-- credentials and they are stored in plain text, which is the same trust
-- placed in this database by every owner email in it.
create table yahoo_auth (
    -- One connection, enforced rather than assumed. A second row would mean
    -- two answers to "which token do we use", and the loser would be
    -- whichever the query happened to order first.
    only_one      boolean primary key default true check (only_one),

    access_token  text not null,
    -- Yahoo may hand back a new refresh token when an access token is
    -- refreshed, and revokes the old one when it does. So this column is
    -- replaced on every refresh that returns one rather than written once at
    -- connection -- keeping the original would eventually authenticate with
    -- a token Yahoo has already thrown away.
    refresh_token text not null,
    expires_at    timestamptz not null,

    connected_at  timestamptz not null default now(),
    connected_by  integer references owners (owner_id),
    refreshed_at  timestamptz,
    -- Which Yahoo account consented, for the admin page to show. Yahoo calls
    -- it a GUID; it is not a secret and it is not an email.
    yahoo_guid    text
);
