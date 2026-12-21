package biz.nagaev.keycloak.registration;

import java.security.SecureRandom;
import java.util.HexFormat;
import java.util.List;
import java.util.function.Predicate;
import java.util.function.Supplier;

import jakarta.ws.rs.core.MultivaluedMap;
import org.keycloak.authentication.FormContext;
import org.keycloak.authentication.ValidationContext;
import org.keycloak.authentication.forms.RegistrationUserCreation;
import org.keycloak.forms.login.LoginFormsProvider;
import org.keycloak.forms.login.freemarker.model.RealmBean;
import org.keycloak.forms.login.freemarker.model.RegisterBean;
import org.keycloak.models.ModelException;
import org.keycloak.models.UserModel;
import org.keycloak.provider.ProviderConfigProperty;
import org.keycloak.representations.idm.AbstractUserRepresentation;
import org.keycloak.userprofile.AttributeChangeListener;
import org.keycloak.userprofile.Attributes;
import org.keycloak.userprofile.UserProfile;

/** Replaces only the profile-creation execution of a copied registration form. */
public final class TechnicalRegistration extends RegistrationUserCreation {
    private static final String ID = "technical-login-registration";
    private static final SecureRandom RANDOM = new SecureRandom();

    @Override public String getId() { return ID; }
    @Override public String getDisplayType() { return "AD technical login (email registration)"; }
    @Override public String getHelpText() { return "Use first, instead of Registration User Profile Creation."; }
    @Override public boolean isConfigurable() { return true; }
    @Override public List<ProviderConfigProperty> getConfigProperties() {
        return List.of(property("ldapId", "LDAP component ID"), property("creationDn", "Allowed creation OU (full DN)"),
                       property("groupDn", "Registration group DN"), property("suffix", "AD UPN suffix"));
    }
    private static ProviderConfigProperty property(String key, String name) {
        return new ProviderConfigProperty(key, name, name, ProviderConfigProperty.STRING_TYPE, null);
    }

    /** The built-in templates anchor the password fields to the email only in this view. */
    public static final class EmailView extends RealmBean {
        EmailView(FormContext ctx) { super(ctx.getRealm()); }
        @Override public boolean isRegistrationEmailAsUsername() { return true; }
    }

    @Override public void buildPage(FormContext ctx, LoginFormsProvider form) {
        super.buildPage(ctx, form);
        form.setAttributeMapper(values -> {
            if (values.get("register") instanceof RegisterBean bean && values.get("profile") == bean) {
                bean.getAttributes().removeIf(a -> UserModel.USERNAME.equals(a.getName()));
                bean.getAttributesByName().remove(UserModel.USERNAME);
                bean.getFormData().remove(UserModel.USERNAME);
                values.put("realm", new EmailView(ctx));
            }
            return values;
        });
    }

    static String randomLogin() {
        byte[] bytes = new byte[8];
        RANDOM.nextBytes(bytes);
        return "cl_" + HexFormat.of().formatHex(bytes);
    }

    static String choose(Supplier<String> generate, Predicate<String> taken) {
        for (int attempt = 0; attempt < 5; attempt++) {
            String value = generate.get();
            if (!taken.test(value)) return value;
        }
        throw new ModelException("Unable to allocate a unique AD technical login");
    }

    static void setLogin(MultivaluedMap<String, String> form, String login) {
        // Keycloak accepts user.attributes.* aliases. Never trust a submitted identity.
        form.keySet().removeIf(k -> k.equalsIgnoreCase("username") || k.equalsIgnoreCase("user.attributes.username"));
        form.putSingle(UserModel.USERNAME, login);
    }

    @Override public void validate(ValidationContext ctx) {
        var realm = ctx.getRealm();
        if (realm.isRegistrationEmailAsUsername() || !realm.isLoginWithEmailAllowed() ||
            realm.isDuplicateEmailsAllowed() || realm.isEditUsernameAllowed()) {
            throw new ModelException("Incompatible technical registration realm settings");
        }
        var session = ctx.getSession();
        if (session.getAttribute("UP_REGISTER") != null) {
            throw new ModelException("Technical registration must be the first profile action");
        }
        String login = choose(TechnicalRegistration::randomLogin,
                              name -> session.users().getUserByUsername(realm, name) != null);
        // Request scope only. The factory instance is shared by all requests.
        session.setAttribute(ID, login);
        setLogin(ctx.getHttpRequest().getDecodedFormParameters(), login);
        super.validate(ctx);
    }

    @Override public UserProfile getOrCreateUserProfile(FormContext ctx, MultivaluedMap<String,String> form) {
        UserProfile profile = super.getOrCreateUserProfile(ctx, form);
        String login = (String) ctx.getSession().getAttribute(ID);
        if (login == null || !login.equals(profile.getAttributes().getFirst(UserModel.USERNAME))) {
            throw new ModelException("Unexpected technical login in registration profile");
        }
        return new DirectoryProfile(profile, ctx, login);
    }

    // Hook create() before Keycloak records REGISTER success. All built-in validation,
    // organization invitations, email verification, password and required actions stay intact.
    private record DirectoryProfile(UserProfile source, FormContext ctx, String login) implements UserProfile {
        @Override public void validate() { source.validate(); }
        @Override public Attributes getAttributes() { return source.getAttributes(); }
        @Override public void update(boolean remove, AttributeChangeListener... listeners) { source.update(remove, listeners); }
        @Override public <R extends AbstractUserRepresentation> R toRepresentation(boolean full) {
            return source.toRepresentation(full);
        }
        @Override public UserModel create() {
            try {
                var ad = Directory.open(ctx);
                ad.preflight(login, getAttributes().getFirst(UserModel.EMAIL));
                UserModel user = source.create();
                ad.finish(user, login);
                return user;
            } catch (Exception failure) {
                ctx.getSession().getTransactionManager().setRollbackOnly();
                throw new ModelException("AD registration failed for " + login + ". Check the creation OU before retrying.", failure);
            }
        }
    }
}
