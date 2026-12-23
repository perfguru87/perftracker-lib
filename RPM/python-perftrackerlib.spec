%define _ver %(grep "__version__ = " ../perftrackerlib/__init__.py | cut -d'"' -f 2)

Name:		python-perftrackerlib
Version:	%{_ver}
Release:	0%{?dist}
Summary:	The perftracker client libraries.

Group:		Development/Libraries
License:	MIT
Source:		sources

BuildRequires:	python3-devel >= 3.9 python3-setuptools
Requires:	python3 >= 3.9

%description
The pertrackerlib is a set of libraries for performance testing and perftracker
https://github.com/perfguru87/perftracker

%prep
ln -fsn ../../../ sources

%build
cd sources/
%{__python3} ./setup.py build

%install
cd sources/
%{__python3} ./setup.py install -O1 --root=$RPM_BUILD_ROOT

%clean
rm -rf $RPM_BUILD_ROOT

%files
%defattr(-,root,root,-)
%{python3_sitelib}/perftrackerlib/
%exclude %{python3_sitelib}/perftrackerlib-*.egg-info/
%exclude %{python3_sitelib}/test/

%changelog
* Thu Jul 26 2018 <perfguru87@gmail.com>
- initial version
