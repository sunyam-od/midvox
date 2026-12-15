import DiscordProvider from "next-auth/providers/discord";
import { AuthOptions } from "next-auth";

function runtimeEnv(name: string): string {
  return process.env[name]?.trim() || "";
}

export const authOptions: AuthOptions = {
  secret: process.env.NEXTAUTH_SECRET,
  session: { strategy: "jwt" },
  useSecureCookies: process.env.NODE_ENV === "production",
  providers: [
    DiscordProvider({
      // Validate the issuer parameter included in Discord's OAuth callback.
      issuer: "https://discord.com",
      clientId: runtimeEnv("DISCORD_CLIENT_ID"),
      clientSecret: runtimeEnv("DISCORD_CLIENT_SECRET"),
      authorization: { params: { scope: "identify guilds" } },
    }),
  ],
  callbacks: {
    async jwt({ token, account }) {
      if (account) {
        token.accessToken = account.access_token;
      }
      return token;
    },
    async session({ session, token }) {
      if (session.user) {
        // @ts-ignore
        session.user.id = token.sub;
        // @ts-ignore
        session.accessToken = token.accessToken;
      }
      return session;
    },
  },
  pages: {
    signIn: "/",
    // Send OAuth failures back to the site so the reason is visible instead of
    // showing NextAuth's generic error page.
    error: "/",
  },
};
