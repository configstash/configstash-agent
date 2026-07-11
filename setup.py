from setuptools import find_packages, setup

setup(
    name="configstash-agent",
    version="0.1.0",
    packages=find_packages(),
    install_requires=[
        "netmiko>=4.4.0",
        "click>=8.1.7",
        "pyyaml>=6.0.2",
        "requests>=2.32.4",
        "croniter>=3.0.3",
    ],
    entry_points={
        "console_scripts": [
            "configstash-agent=configstash_agent.cli:main",
        ],
    },
    python_requires=">=3.12",
)
